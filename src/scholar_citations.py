"""
DOI metrics: Altmetric score and Google Scholar citations.

Fetches and caches results for two weeks. Uses Crossref first to verify that
Rummer, Bergseth, or Wu are authors; the API answers 401 if not, or 503 if that
could not be checked. No page-content author check after fetching.
"""

import json
import logging
import os
import re
import unicodedata
from dataclasses import asdict, dataclass
from datetime import datetime, timedelta
from pathlib import Path
from urllib.parse import quote, unquote, urlparse

import requests
import requests.adapters
from bs4 import BeautifulSoup, Tag

from .altmetric import AltmetricUnavailableError, fetch_altmetric_details
from .atomic_json import write_json_atomic
from .crossref import (
    CrossrefResponse,
    CrossrefUnavailableError,
    crossref_response_from_message,
    get_crossref_works_response,
)
from .doi_utils import normalize_doi, plain_title, title_key, titles_match
from .path_safety import safe_path_under
from .proxy_config import get_request_proxy_chain, get_request_proxy_chain_summary
from .time_budget import (
    BudgetExceeded,
    TimeBudget,
    get_within,
    proxies_to_try,
    proxy_timeout,
)

logger = logging.getLogger(__name__)

# Scholar uses an uncached session so each proxy attempt gets a real request.
# requests_cache.install_cache() replaces requests.Session with CachedSession,
# so every proxy would otherwise see the same cached response (keyed by URL only).
try:
    import requests_cache

    _OriginalSession = getattr(requests_cache, "OriginalSession", requests.Session)
except ImportError:
    _OriginalSession = requests.Session
_scholar_session = _OriginalSession()
_scholar_session.mount("https://", requests.adapters.HTTPAdapter(max_retries=0))
_scholar_session.mount("http://", requests.adapters.HTTPAdapter(max_retries=0))


USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
)
GOOGLE_SCHOLAR_BASE = "https://scholar.google.com/scholar"

ALLOWED_AUTHORS = ("Rummer", "Bergseth", "Wu")
CACHE_SECONDS = 14 * 24 * 60 * 60  # 2 weeks
CACHE_SECONDS_BLOCKED_OR_WARNING = 24 * 60 * 60  # 1 day when Scholar blocked or request failed
# Half the daily revalidation interval, so the cron's own warnings expire before its next run
CACHE_SECONDS_ALTMETRIC_WARNING = 12 * 60 * 60
CACHE_SECONDS_CROSSREF = 30 * 24 * 60 * 60  # 1 month for Crossref API endpoint
# An outage with no data to serve is remembered only long enough to absorb a burst
CACHE_SECONDS_UNAVAILABLE = 5 * 60

# Result of last fetch; stored in cache for debugging and revalidation
FETCH_RESULT_SUCCESS = "success"
FETCH_RESULT_AUTHOR_NOT_ALLOWED = "author_not_allowed"
FETCH_RESULT_NOT_FOUND = "not_found"
FETCH_RESULT_BLOCKED = "blocked"
FETCH_RESULT_ERROR = "error"

_NO_CROSSREF_METADATA = "Crossref returned no metadata (API error or DOI not found)"
_CROSSREF_UNAVAILABLE_WARNING = "Crossref request failed; showing previously cached data"
_ALTMETRIC_UNAVAILABLE_WARNING = "Altmetric request failed; showing previously cached data"
_ALTMETRIC_EMBED_WARNING = "Altmetric badge request failed; counts may be previously cached"
# Details fields the badge embed supplies
_ALTMETRIC_EMBED_FIELDS = (
    "score",
    "cited_by_posts_count",
    "cited_by_accounts_count",
    "cited_by_msm_count",
    "cited_by_bluesky_count",
    "cited_by_tweeters_count",
    "cited_by_peer_review_sites_count",
    "mendeley_readers",
)
CACHE_DIR = os.environ.get("DOI_METRICS_CACHE_DIR", "")
if not CACHE_DIR:
    base = os.environ.get("CACHE_DIR", "cache")
    CACHE_DIR = os.path.join(base, "doi_metrics")
CACHE_DIR = os.path.abspath(CACHE_DIR)


_CACHE_SAFE_STEM_PATTERN = r"[A-Za-z0-9_.%~()+,;-]+"
_CACHE_SAFE_STEM_RE = re.compile(rf"^{_CACHE_SAFE_STEM_PATTERN}$")
_CACHE_JSON_BASENAME_RE = re.compile(
    rf"^(?P<prefix>crossref|scholar|altmetric)_(?P<safe>{_CACHE_SAFE_STEM_PATTERN})\.json$"
)
_ALLOWED_CACHE_PREFIX = frozenset({"crossref", "scholar", "altmetric"})


def _doi_metrics_cache_file(doi: str, prefix: str) -> Path | None:
    """Resolved cache file path for a DOI + kind, or ``None`` if inputs are not cache-safe."""
    if prefix not in _ALLOWED_CACHE_PREFIX:
        return None
    return _cache_path_for_stem(_normalize_doi_for_cache(doi), prefix)


def _cache_path_for_stem(safe: str, prefix: str) -> Path | None:
    if not _CACHE_SAFE_STEM_RE.fullmatch(safe):
        return None
    name = f"{prefix}_{safe}.json"
    if not _CACHE_JSON_BASENAME_RE.match(name):
        return None
    os.makedirs(CACHE_DIR, exist_ok=True)
    return safe_path_under(CACHE_DIR, name)


def _listdir_cache_json_path(name: str) -> Path | None:
    """Resolve ``name`` under the DOI metrics cache root if it is a valid cache basename."""
    if not _CACHE_JSON_BASENAME_RE.match(name):
        return None
    return safe_path_under(CACHE_DIR, name)


def _quote_cache_stem(stem: str) -> str:
    return quote(
        stem,
        safe="ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789_.-",
    )


def _normalize_doi_for_cache(doi: str) -> str:
    """Filename stem for a DOI, different for every DOI.

    Only the slash after the ``10.x`` prefix becomes ``_``. Later slashes and colons are
    percent-encoded, so ``a/b``, ``a:b`` and ``a_b`` do not share a file.
    """
    prefix, slash, suffix = normalize_doi(doi).partition("/")
    return _quote_cache_stem(f"{prefix}_{suffix}" if slash else prefix)


def _old_cache_stem(doi: str) -> str:
    """Stem used before, with every slash and colon as ``_``."""
    return _quote_cache_stem(normalize_doi(doi).replace("/", "_").replace(":", "_"))


def _doi_metrics_cache_to_read(doi: str, prefix: str) -> Path | None:
    """The existing cache file for ``doi``, under its current or else its old name."""
    for path in (
        _doi_metrics_cache_file(doi, prefix),
        _cache_path_for_stem(_old_cache_stem(doi), prefix),
    ):
        if path is None or not path.is_file():
            continue
        data = _read_cache_json_object(path) or {}
        # An old name can belong to another DOI; the oldest entries have no doi
        if _normalized_doi_from_cache_data(data) in (None, normalize_doi(doi)):
            return path
    return None


def _read_cache_json_object(path: Path) -> dict | None:
    """Read a cache JSON file when it contains an object; treat other JSON as corrupt."""
    try:
        with path.open(encoding="utf-8") as f:
            data = json.load(f)
    except json.JSONDecodeError, OSError:
        return None
    return data if isinstance(data, dict) else None


def _normalized_doi_from_cache_data(data: dict) -> str | None:
    """Return a normalized cache DOI when the field is present and string-like."""
    doi = data.get("doi")
    if not isinstance(doi, str) or not doi.strip():
        return None
    return normalize_doi(doi)


def _parse_cache_datetime(value: object) -> datetime | None:
    """Parse cache timestamps and ignore malformed values."""
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None


def _now_for_comparison(dt: datetime) -> datetime:
    """Return a current datetime compatible with ``dt`` for comparisons."""
    return datetime.now(dt.tzinfo) if dt.tzinfo is not None else datetime.now()


def _doi_from_cache_filename(name: str, expected_prefix: str) -> str | None:
    """Best-effort DOI recovery from cache filename for legacy or invalid JSON cache entries."""
    match = _CACHE_JSON_BASENAME_RE.match(name)
    if not match or match.group("prefix") != expected_prefix:
        return None
    # The first "_" is the slash after the prefix; any other one is taken as part of the DOI
    doi = unquote(match.group("safe").replace("_", "/", 1))
    return normalize_doi(doi) if doi else None


def _doi_from_cache_file_or_name(path: Path, name: str, expected_prefix: str) -> str | None:
    """Read DOI from cache JSON, falling back to the legacy filename encoding."""
    data = _read_cache_json_object(path)
    if data is not None:
        doi = _normalized_doi_from_cache_data(data)
        if doi:
            return doi
    return _doi_from_cache_filename(name, expected_prefix)


_NAME_TOKEN_RE = re.compile(r"[^\W\d_]+(?:[-\u2010'’][^\W\d_]+)*")
_NAME_SUFFIXES = frozenset({"jr", "sr", "phd"})
_ALLOWED_SURNAMES = frozenset(a.casefold() for a in ALLOWED_AUTHORS)


def _is_initials(token: str) -> bool:
    """True for "J" or "JL" as in "Rummer JL"; an all-capitals allowed surname is not."""
    return len(token) <= 3 and token.isupper() and token.casefold() not in _ALLOWED_SURNAMES


def _has_allowed_surname(name: str) -> bool:
    """
    True if the surname in ``name`` is exactly an allowed one, or has it as a hyphenated part.
    The surname is the last word before a comma or before trailing initials and suffixes.
    """
    # NFC keeps an accented letter in one piece, so "Wü" is not read as "Wu"
    tokens = _NAME_TOKEN_RE.findall(unicodedata.normalize("NFC", name).split(",")[0])
    while len(tokens) > 1 and (_is_initials(tokens[-1]) or tokens[-1].casefold() in _NAME_SUFFIXES):
        tokens.pop()
    if not tokens:
        return False
    return not _ALLOWED_SURNAMES.isdisjoint(re.split(r"[-\u2010]", tokens[-1].casefold()))


def _authors_contain_allowed(
    authors: list[str] | None,
    author_families: list[str] | None = None,
) -> bool:
    """Return True if any author's surname is Rummer, Bergseth, or Wu."""
    # Crossref family names are surnames already; full names are parsed
    return any(map(_has_allowed_surname, [*(author_families or []), *(authors or [])]))


def _may_record_an_outage(data: dict, prefix: str) -> bool:
    """
    True for a "nothing found" entry that may only mean Crossref was unreachable.
    v1.2.31 kept a failed ``/crossref`` request for 30 days, as an error or, for a
    non-OK body, as ``not_found``, and an outage on the other routes as a ``not_found`` rejection, without ``crossref_checked``, for 14.
    """
    if data.get("found") is not False:
        return False
    result = data.get("last_fetched_result")
    if prefix != "crossref":
        return result == FETCH_RESULT_NOT_FOUND and not data.get("crossref_checked")
    non_ok_body = data.get("error_reason") == "Crossref API returned no data or non-OK status"
    if result != FETCH_RESULT_ERROR and not non_ok_body:
        return False
    fetched = _parse_cache_datetime(data.get("fetched_at"))
    if fetched is None:
        return True
    age = _now_for_comparison(fetched).timestamp() - fetched.timestamp()
    return age > CACHE_SECONDS_UNAVAILABLE


def _read_cache(doi: str, prefix: str) -> tuple[dict | None, bool]:
    """Return (cached_value, is_expired). Cached value has 'value' and 'expires_at'."""
    p = _doi_metrics_cache_to_read(doi, prefix)
    if p is None:
        return None, True
    try:
        data = _read_cache_json_object(p)
        if data is None:
            return None, True
        exp_dt = _parse_cache_datetime(data.get("expires_at"))
        if exp_dt is None:
            return None, True
        if _now_for_comparison(exp_dt) > exp_dt or _may_record_an_outage(data, prefix):
            return data, True
        return data, False
    except OSError, TypeError:
        return None, True


def list_cached_successful_dois() -> set[str]:
    """Return DOIs that have successful scholar or altmetric cache (found=True, no warning)."""
    dois: set[str] = set()
    if not os.path.isdir(CACHE_DIR):
        return dois
    for prefix in ("scholar_", "altmetric_"):
        for name in os.listdir(CACHE_DIR):
            if not name.startswith(prefix) or not name.endswith(".json"):
                continue
            p = _listdir_cache_json_path(name)
            if p is None:
                continue
            data = _read_cache_json_object(p)
            if data is None:
                continue
            doi = _normalized_doi_from_cache_data(data)
            if data.get("found") and doi and not data.get("warning"):
                dois.add(doi)
    return dois


def list_cached_dois_with_scholar_cache() -> set[str]:
    """Return DOIs that have a scholar cache file (any result, including found=False). Used to avoid refetching 401s every run."""
    dois: set[str] = set()
    if not os.path.isdir(CACHE_DIR):
        return dois
    prefix = "scholar_"
    for name in os.listdir(CACHE_DIR):
        if not name.startswith(prefix) or not name.endswith(".json"):
            continue
        p = _listdir_cache_json_path(name)
        if p is None:
            continue
        doi = _doi_from_cache_file_or_name(p, name, "scholar")
        if doi:
            dois.add(doi)
    return dois


def list_cached_dois_with_warning(
    prefixes: tuple[str, ...] = ("scholar_", "altmetric_"),
) -> set[str]:
    """Return DOIs that have a scholar or altmetric cache entry with a warning (blocked/failed)."""
    dois: set[str] = set()
    if not os.path.isdir(CACHE_DIR):
        return dois
    for prefix in prefixes:
        for name in os.listdir(CACHE_DIR):
            if not name.startswith(prefix) or not name.endswith(".json"):
                continue
            p = _listdir_cache_json_path(name)
            if p is None:
                continue
            data = _read_cache_json_object(p)
            if data is None:
                continue
            doi = _normalized_doi_from_cache_data(data)
            if not data.get("warning") or not doi:
                continue
            # An old file is never rewritten, so a newer one replaces its warning
            if _doi_metrics_cache_to_read(doi, prefix.rstrip("_")) not in (None, p):
                continue
            dois.add(doi)
    return dois


def list_cached_successful_dois_older_than(seconds: int) -> set[str]:
    """
    Return DOIs whose successful Scholar cache (found=True, no warning) is older than given seconds.
    Altmetric entries are not considered: they expire on their own schedule.
    """
    dois: set[str] = set()
    if not os.path.isdir(CACHE_DIR):
        return dois
    for name in os.listdir(CACHE_DIR):
        if not name.startswith("scholar_") or not name.endswith(".json"):
            continue
        p = _listdir_cache_json_path(name)
        if p is None:
            continue
        data = _read_cache_json_object(p)
        if data is None:
            continue
        doi = _normalized_doi_from_cache_data(data)
        if not data.get("found") or not doi or data.get("warning"):
            continue
        # A file with a legacy name counts only until the DOI has one under the current name
        fetched_dt = scholar_fetched_at(doi) or _fetched_at(data, p)
        if fetched_dt is None:
            continue
        if _now_for_comparison(fetched_dt).timestamp() - fetched_dt.timestamp() >= seconds:
            dois.add(doi)
    return dois


def scholar_fetched_at(doi: str) -> datetime | None:
    """When the Scholar entry for ``doi`` was last written, or None if there is none."""
    p = _doi_metrics_cache_to_read(doi, "scholar")
    if p is None:
        return None
    return _fetched_at(_read_cache_json_object(p) or {}, p)


def _fetched_at(data: dict, path: Path) -> datetime | None:
    """When a cache file was written: its fetched_at field if present, else its mtime."""
    fetched = _parse_cache_datetime(data.get("fetched_at"))
    if fetched is not None:
        return fetched
    try:
        return datetime.fromtimestamp(path.stat().st_mtime)
    except OSError:
        return None


def _write_cache(
    doi: str,
    prefix: str,
    value: dict,
    *,
    cache_seconds: int | None = None,
    previous_cached: dict | None = None,
) -> str:
    """
    Write cache entry and return its fetched_at. value should include last_fetched_result.
    When last_fetched_result != success, last_successful_fetch is preserved from previous_cached.
    """
    doi_key = normalize_doi(doi)
    now = datetime.now()
    ttl = cache_seconds if cache_seconds is not None else CACHE_SECONDS
    expires = now + timedelta(seconds=ttl)
    data = {
        **value,
        "expires_at": expires.isoformat(),
        "fetched_at": now.isoformat(),
        "doi": doi_key,
    }
    if data.get("last_fetched_result") == FETCH_RESULT_SUCCESS:
        data["last_successful_fetch"] = now.isoformat()
    elif previous_cached is not None:
        prev = previous_cached.get("last_successful_fetch")
        if prev:
            data["last_successful_fetch"] = prev
    p = _doi_metrics_cache_file(doi_key, prefix)
    if p is None:
        logger.warning(
            "Refusing to write DOI metrics cache (invalid doi/prefix): %s %s", doi_key, prefix
        )
        return data["fetched_at"]
    try:
        write_json_atomic(p, data)
    except OSError as e:
        logger.warning("Failed to write DOI metrics cache: %s", e)
    return data["fetched_at"]


# Scholar's labels before a title, such as [PDF][PDF] or [CITATION][C]
_TITLE_LABELS_RE = re.compile(r"^(?:\s*\[[^\]]{1,12}\])+")


def _cited_by_count(result: Tag) -> int:
    """Count from one result's "Cited by" link; a result without one has no citations yet."""
    for a in result.find_all("a", href=True):
        m = re.match(r"Cited by (\d+)", a.get_text(strip=True))
        if m:
            return int(m.group(1))
    return 0


def _matching_result(results: list[tuple[str, Tag]], title: str) -> Tag | None:
    """
    The result for the article called ``title``. An exact title wins; otherwise the
    shortened or subtitled matches must all carry one title, so none is picked by guess.
    """
    expected = _TITLE_LABELS_RE.sub("", plain_title(title)).strip()
    wanted = title_key(expected)
    if wanted:
        for found, result in results:
            if title_key(found) == wanted:
                return result
    # Only Scholar cuts titles short: an ellipsis in Crossref's is part of the title
    expected = expected.rstrip(".\u2026 ")
    partial = [(title_key(t), r) for t, r in results if titles_match(expected, t)]
    return partial[0][1] if len({key for key, _ in partial}) == 1 else None


def _parse_scholar_citations(
    soup: BeautifulSoup, title: str | None = None
) -> tuple[int | None, bool] | None:
    """
    Extract the citation count of the article called ``title`` from a Scholar results page.
    Returns (citations, False) for a matching result, (None, True) when the article is not
    on a genuine results or "did not match any articles" page, and None for any other page.
    Without a title, only a sole result is trusted.
    """
    results: list[tuple[str, Tag]] = []
    for heading in soup.select(".gs_r h3, .gs_ri h3"):
        found = _TITLE_LABELS_RE.sub("", " ".join(heading.get_text().split())).strip()
        if not found.startswith("User profiles for"):
            results.append((found, heading.find_parent(class_=["gs_ri", "gs_r"])))

    if not results:
        return (None, True) if "did not match any articles" in soup.get_text() else None

    if not title:
        return (_cited_by_count(results[0][1]), False) if len(results) == 1 else (None, True)

    match = _matching_result(results, title)
    return (None, True) if match is None else (_cited_by_count(match), False)


def _scholar_search(
    query: str,
    headers: dict,
    proxies: dict | None,
    title: str | None = None,
    budget: TimeBudget | None = None,
) -> tuple[int | None, bool] | None:
    """
    Run one Google Scholar search and parse the result.
    Returns (citations, no_match) on success, or None if the request failed, was blocked
    or returned a page that is not a search result.
    """
    url = f"{GOOGLE_SCHOLAR_BASE}?hl=en&as_sdt=0%2C5&q={quote(query)}&btnG="
    resp = get_within(
        budget,
        _scholar_session,
        url,
        headers=headers,
        timeout=proxy_timeout(budget),
        proxies=proxies,
    )
    if not resp.ok:
        logger.warning(
            "Google Scholar search failed (%s) for query: %.60s", resp.status_code, query
        )
        return None
    final_url = resp.url or url
    # A recognised page is a result even if its scripts mention captcha
    if _is_scholar_url(final_url):
        result = _parse_scholar_citations(BeautifulSoup(resp.text, "html.parser"), title)
        if result is not None:
            return result
    if _is_blocked_response(resp.text, final_url):
        logger.warning("Google Scholar appears to be blocking requests (CAPTCHA/IP block)")
    else:
        logger.warning("Google Scholar returned an unrecognised page (e.g. consent wall)")
    logger.debug(
        "Unusable response: url=%s status=%s body_snippet=%.500s",
        resp.url,
        resp.status_code,
        (resp.text or "").strip()[:500],
    )
    return None


def _scholar_search_with_proxy_retries(
    query: str, headers: dict, title: str | None = None, budget: TimeBudget | None = None
) -> tuple[int | None, bool] | None:
    """
    Try Google Scholar search: Tor proxy first (up to 3 attempts, same proxy),
    then each SOCKS5 proxy in turn. Returns first successful result or None.
    Raises BudgetExceeded when time runs out, or when nothing succeeded and a budget's time
    limit cut a proxy off: neither is evidence of a block.
    """
    proxies_list = get_request_proxy_chain()
    chain_summary = get_request_proxy_chain_summary()
    logger.info("Scholar proxy chain: %s (%d attempts)", chain_summary, len(proxies_list))
    if not proxies_list:
        logger.warning("Scholar proxy chain is empty; cannot query Google Scholar for %.60s", query)
        return None

    last_e: requests.RequestException | None = None
    got_http_response = False  # True if any attempt got HTTP (even blocked/non-200)
    for proxies in proxies_to_try(budget, proxies_list):
        try:
            result = _scholar_search(query, headers, proxies, title, budget)
            got_http_response = True
            if result is not None:
                return result
        except BudgetExceeded:
            raise
        except requests.RequestException as e:
            last_e = e
            logger.debug("Scholar search failed with proxy: %s", e)
            continue
    if budget is not None and budget.hung:
        raise BudgetExceeded(f"Scholar proxies timed out for query {query[:60]}")
    if last_e is not None and not got_http_response:
        logger.warning(
            "Scholar unreachable for query %.60s: all %d attempts failed with connection error (e.g. %s). Check TOR_PROXY reachability and SOCKS5_PROXIES.",
            query,
            len(proxies_list),
            last_e,
        )
    elif got_http_response:
        logger.warning(
            "Scholar returned blocked/unrecognised pages or non-200 for all %d proxies for query %.60s",
            len(proxies_list),
            query,
        )
    return None


# .com, .com.au, .co.uk, .de and so on: Scholar can redirect to a country domain
_SCHOLAR_HOST_RE = re.compile(r"scholar\.google\.(com(\.[a-z]{2})?|co\.[a-z]{2}|[a-z]{2})")


def _is_scholar_url(url: str) -> bool:
    """True if the URL's host is Google Scholar; its query string is not evidence."""
    return _SCHOLAR_HOST_RE.fullmatch(urlparse(url).hostname or "") is not None


def _is_blocked_response(html: str, url: str) -> bool:
    """Detect if Google Scholar has blocked the request (CAPTCHA / rate limit page)."""
    if not _is_scholar_url(url):
        return True
    lower = html.lower()
    # Normal Scholar result pages (or consent/cookie wall) contain one of these; if present, not a block page
    _valid_signals = (
        "cited by",
        "did not match any articles",
        "your search",  # "Your search - ... - did not match any articles"
        "showing the best result",  # single-result layout
        "see all results",
        "related articles",
        "before you continue",  # consent/cookie wall
        "we use cookies",
    )
    if any(s in lower for s in _valid_signals):
        return False
    # Block signals (captcha/recaptcha can appear in scripts on normal pages, so only block
    # when we don't have valid result content above)
    if "captcha" in lower or "recaptcha" in lower:
        return True
    if any(
        x in lower
        for x in (
            "unusual traffic",
            "automated queries",
            "our systems have detected",
            "sorry, we have detected",
        )
    ):
        return True
    return False


def _last_fetch_from_cache(cached: dict, doi: str, prefix: str) -> str | None:
    """Last fetch timestamp from cache: use fetched_at if present, else file mtime."""
    fetched_at = cached.get("fetched_at")
    if isinstance(fetched_at, str) and fetched_at:
        return fetched_at
    p = _doi_metrics_cache_file(doi, prefix)
    if p is None:
        return None
    try:
        return datetime.fromtimestamp(p.stat().st_mtime).isoformat()
    except OSError:
        return None


def _has_crossref_data(cached: dict | None) -> bool:
    """True if a Crossref cache entry holds a successful response, expired or not."""
    return bool(cached and cached.get("found") and cached.get("data"))


def _request_crossref(
    doi: str, force_refresh: bool, budget: TimeBudget | None = None
) -> dict | None:
    """
    Return a usable Crossref works response, or None if Crossref does not have the DOI.
    Raises CrossrefUnavailableError for anything else, so callers keep cached data.
    """
    raw = get_crossref_works_response(doi, force_refresh=force_refresh, budget=budget)
    if raw is not None and (raw.get("status") != "ok" or not raw.get("message")):
        raise CrossrefUnavailableError("Crossref returned no data or non-OK status")
    return raw


def get_crossref_metadata_cached(
    doi: str, force_refresh: bool = False, budget: TimeBudget | None = None
) -> CrossrefResponse | None:
    """
    Get Crossref metadata (authors, title, etc.) for a DOI using the shared 1-month file cache.
    Used by Altmetric and Google Scholar so they reuse the same Crossref data as the /crossref
    endpoint instead of hitting the API separately. On cache miss, fetches from API and writes cache.
    If Crossref is unavailable, returns previously cached metadata even when expired, and raises
    CrossrefUnavailableError when there is none.
    """
    doi = normalize_doi(doi)
    cached, expired = _read_cache(doi, "crossref")
    if not force_refresh and cached is not None and not expired:
        if _has_crossref_data(cached):
            message = cached["data"].get("message")
            if message:
                return crossref_response_from_message(message)
        # A cached failed request says nothing about the DOI, so ask again
        if cached.get("last_fetched_result") != FETCH_RESULT_ERROR:
            return None

    try:
        raw = _request_crossref(doi, force_refresh, budget)
    except CrossrefUnavailableError:
        if _has_crossref_data(cached):
            return crossref_response_from_message(cached["data"].get("message"))
        raise
    if raw is None:
        return None
    _write_cache(
        doi,
        "crossref",
        {"found": True, "data": raw, "last_fetched_result": FETCH_RESULT_SUCCESS},
        cache_seconds=CACHE_SECONDS_CROSSREF,
    )
    return crossref_response_from_message(raw["message"])


def _recheck_crossref(doi: str, budget: TimeBudget | None = None) -> CrossrefResponse | None:
    """Re-read metadata for a cached allowlist rejection; an outage leaves the rejection."""
    try:
        return get_crossref_metadata_cached(doi, budget=budget)
    except CrossrefUnavailableError:
        return None


@dataclass
class AltmetricResult:
    doi: str
    score: int | None
    found: bool  # True if authors validated
    details: dict | None = None  # Full Altmetric data for API response
    last_fetch: str | None = None  # ISO timestamp when data was last fetched
    last_successful_fetch: str | None = None  # When we last had found=True
    last_fetched_result: str | None = None  # success | author_not_allowed | not_found | error
    error_reason: str | None = None  # When found=False: why (for API JSON)


def _keep_previous_altmetric(
    doi: str,
    cached: dict | None,
    warning: str,
    *,
    partial: dict | None = None,
    refetch: bool = False,
) -> AltmetricResult:
    """
    Serve what was cached before a failed lookup and mark it for retry.
    ``partial`` holds details read without the badge embed: its values win, and the
    cached entry only fills in what the embed would have supplied.
    ``refetch`` makes the retry bypass the HTTP caches, which after a failed forced
    refresh still hold the older responses; a pending one is carried over.
    Call only once the author is known to be allowed, or when ``cached`` was found.
    """
    previous = cached if cached and cached.get("found") else None
    if partial is None:
        score = previous.get("score") if previous else None
        details = previous.get("details") if previous else {"doi": doi, "score": None}
    else:
        old = {}
        if previous:
            # An entry can hold a score without details
            old = {**(previous.get("details") or {}), "score": previous.get("score")}
        details = dict(partial)
        for field in _ALTMETRIC_EMBED_FIELDS:
            if details.get(field) is None:
                details[field] = old.get(field)
        score = details["score"]
    fetched_at = _write_cache(
        doi,
        "altmetric",
        {
            "found": True,
            "score": score,
            "details": details,
            # Makes the revalidation script retry on its next run
            "warning": warning,
            "last_fetched_result": FETCH_RESULT_ERROR,
            "refetch": refetch or bool(cached and cached.get("refetch")),
        },
        cache_seconds=CACHE_SECONDS_ALTMETRIC_WARNING,
        previous_cached=previous,
    )
    return AltmetricResult(
        doi=doi,
        score=score,
        found=True,
        details=details,
        last_fetch=fetched_at,
        last_successful_fetch=previous.get("last_successful_fetch") if previous else None,
        last_fetched_result=FETCH_RESULT_ERROR,
    )


def _altmetric_without_crossref(
    doi: str, cached: dict | None, *, refetch: bool = False
) -> AltmetricResult:
    """Keep previous Altmetric data when authors cannot be checked; never cache a rejection."""
    if not cached or not cached.get("found"):
        return AltmetricResult(
            doi=doi,
            score=None,
            found=False,
            last_fetch=datetime.now().isoformat(),
            last_fetched_result=FETCH_RESULT_ERROR,
            error_reason=_NO_CROSSREF_METADATA,
        )
    return _keep_previous_altmetric(doi, cached, _CROSSREF_UNAVAILABLE_WARNING, refetch=refetch)


def fetch_altmetric_score(
    doi: str, force_refresh: bool = False, budget: TimeBudget | None = None
) -> AltmetricResult:
    """
    Fetch Altmetric data for a DOI. Cached for 2 weeks.
    Returns found=False (401) if Crossref does not list Rummer, Bergseth, or Wu.
    Uses Crossref first to verify authors; no page-content author check after fetch.
    force_refresh is for dev only (e.g. ?refresh=1); production/cron should not use it.
    """
    doi = normalize_doi(doi)
    cached, expired = _read_cache(doi, "altmetric")
    if not force_refresh and cached is not None and not expired:
        # If we have a cached 401, re-check Crossref; author may have been added or cache was stale
        if cached.get("found") is False and cached.get("error_reason") == "Author not in allowlist":
            crossref_recheck = _recheck_crossref(doi, budget)
            if crossref_recheck and _authors_contain_allowed(
                crossref_recheck.authors, crossref_recheck.author_families
            ):
                # Crossref now has an allowed author; fall through to refetch and refresh cache
                pass
            else:
                return AltmetricResult(
                    doi=doi,
                    score=cached.get("score"),
                    found=False,
                    details=cached.get("details"),
                    last_fetch=_last_fetch_from_cache(cached, doi, "altmetric"),
                    last_successful_fetch=cached.get("last_successful_fetch"),
                    last_fetched_result=cached.get("last_fetched_result"),
                    error_reason=cached.get("error_reason"),
                )
        else:
            return AltmetricResult(
                doi=doi,
                score=cached.get("score"),
                found=cached.get("found", True),
                details=cached.get("details"),
                last_fetch=_last_fetch_from_cache(cached, doi, "altmetric"),
                last_successful_fetch=cached.get("last_successful_fetch"),
                last_fetched_result=cached.get("last_fetched_result"),
                error_reason=cached.get("error_reason"),
            )

    # Crossref (from shared 1-month cache): verify allowed author before fetching
    try:
        crossref = get_crossref_metadata_cached(doi, force_refresh=force_refresh, budget=budget)
    except CrossrefUnavailableError:
        return _altmetric_without_crossref(doi, cached, refetch=force_refresh)
    if not crossref or not _authors_contain_allowed(crossref.authors, crossref.author_families):
        if not crossref:
            reason = _NO_CROSSREF_METADATA
            logger.warning("Altmetric 401 for DOI %s: %s", doi, reason)
        else:
            reason = "Author not in allowlist"
            logger.warning(
                "Altmetric 401 for DOI %s: %s. Crossref authors: %s",
                doi,
                reason,
                (crossref.authors or [])[:10],
            )
        result_code = FETCH_RESULT_AUTHOR_NOT_ALLOWED if crossref else FETCH_RESULT_NOT_FOUND
        fetched_at = _write_cache(
            doi,
            "altmetric",
            {
                "found": False,
                "score": None,
                "details": None,
                "error_reason": reason,
                "crossref_checked": True,
                "last_fetched_result": result_code,
            },
            previous_cached=cached if cached is not None else None,
        )
        return AltmetricResult(
            doi=doi,
            score=None,
            found=False,
            details=None,
            last_fetch=fetched_at,
            last_fetched_result=result_code,
            error_reason=reason,
        )

    refetch = force_refresh or bool(cached and cached.get("refetch"))
    try:
        details = fetch_altmetric_details(doi, force_refresh=refetch, budget=budget)
    except AltmetricUnavailableError as e:
        logger.warning("Altmetric fetch failed for DOI %s: %s", doi, e)
        return _keep_previous_altmetric(
            doi, cached, _ALTMETRIC_UNAVAILABLE_WARNING, refetch=refetch
        )
    if details:
        details_dict = asdict(details)
        if details_dict.pop("embed_failed"):
            return _keep_previous_altmetric(
                doi, cached, _ALTMETRIC_EMBED_WARNING, partial=details_dict, refetch=refetch
            )
        score = details.score
    else:
        details_dict = {"doi": doi, "score": None}
        score = None
    fetched_at = _write_cache(
        doi,
        "altmetric",
        {
            "found": True,
            "score": score,
            "details": details_dict,
            "last_fetched_result": FETCH_RESULT_SUCCESS,
        },
    )
    return AltmetricResult(
        doi=doi,
        score=score,
        found=True,
        details=details_dict,
        last_fetch=fetched_at,
        last_successful_fetch=fetched_at,
        last_fetched_result=FETCH_RESULT_SUCCESS,
    )


@dataclass
class ScholarCitationsResult:
    doi: str
    citations: int | None
    found: bool
    last_fetch: str | None = None  # ISO timestamp when data was last fetched
    last_successful_fetch: str | None = None  # When we last had found=True with citations
    last_fetched_result: str | None = (
        None  # success | author_not_allowed | not_found | blocked | error
    )
    error_reason: str | None = None  # When found=False: why (for API JSON)
    warning: str | None = None  # When found=True but citations=None: e.g. Scholar blocked


def _keep_previous_scholar(
    doi: str,
    cached: dict | None,
    result_code: str,
    warning: str | None = None,
) -> ScholarCitationsResult:
    """
    Cache and return the previous citation count after a lookup that found no new one.
    A warning makes the entry expire within a day and be retried by the next daily run.
    """
    previous = cached if cached and cached.get("found", True) else {}
    value = {
        "found": True,
        "citations": previous.get("citations"),
        "last_fetched_result": result_code,
    }
    if warning:
        value["warning"] = warning
    fetched_at = _write_cache(
        doi,
        "scholar",
        value,
        cache_seconds=CACHE_SECONDS_BLOCKED_OR_WARNING if warning else None,
        previous_cached=cached,
    )
    return ScholarCitationsResult(
        doi=doi,
        citations=value["citations"],
        found=True,
        last_fetch=fetched_at,
        last_successful_fetch=cached.get("last_successful_fetch") if cached else None,
        last_fetched_result=result_code,
        warning=warning,
    )


def _scholar_without_crossref(doi: str, cached: dict | None) -> ScholarCitationsResult:
    """Keep the previous citation count when authors cannot be checked; never cache a rejection."""
    if not cached or not cached.get("found"):
        return ScholarCitationsResult(
            doi=doi,
            citations=None,
            found=False,
            last_fetch=datetime.now().isoformat(),
            last_fetched_result=FETCH_RESULT_ERROR,
            error_reason=_NO_CROSSREF_METADATA,
        )
    return _keep_previous_scholar(doi, cached, FETCH_RESULT_ERROR, _CROSSREF_UNAVAILABLE_WARNING)


def fetch_google_scholar_citations(
    doi: str, force_refresh: bool = False, budget: TimeBudget | None = None
) -> ScholarCitationsResult:
    """
    Fetch Google Scholar citation count for a DOI. Cached for 2 weeks.
    Searches by DOI first; if the article is not among the results, searches by title.
    Returns found=False (401) if Crossref does not list Rummer, Bergseth, or Wu.
    force_refresh is for dev only (e.g. ?refresh=1); production/cron should not use it.
    """
    doi = normalize_doi(doi)
    cached, expired = _read_cache(doi, "scholar")
    if not force_refresh and cached is not None and not expired:
        # If we have a cached 401, re-check Crossref; author may have been added or cache was stale
        if (
            cached.get("found") is False
            and cached.get("error_reason")
            and "allowlist" in (cached.get("error_reason") or "")
        ):
            crossref_recheck = _recheck_crossref(doi, budget)
            if crossref_recheck and _authors_contain_allowed(
                crossref_recheck.authors, crossref_recheck.author_families
            ):
                pass  # Fall through to refetch and refresh cache
            else:
                return ScholarCitationsResult(
                    doi=doi,
                    citations=cached.get("citations"),
                    found=False,
                    last_fetch=_last_fetch_from_cache(cached, doi, "scholar"),
                    last_successful_fetch=cached.get("last_successful_fetch"),
                    last_fetched_result=cached.get("last_fetched_result"),
                    error_reason=cached.get("error_reason"),
                    warning=cached.get("warning"),
                )
        else:
            return ScholarCitationsResult(
                doi=doi,
                citations=cached.get("citations"),
                found=cached.get("found", True),
                last_fetch=_last_fetch_from_cache(cached, doi, "scholar"),
                last_successful_fetch=cached.get("last_successful_fetch"),
                last_fetched_result=cached.get("last_fetched_result"),
                error_reason=cached.get("error_reason"),
                warning=cached.get("warning"),
            )

    # Crossref (from shared 1-month cache): verify allowed author and get title for fallback
    try:
        crossref = get_crossref_metadata_cached(doi, force_refresh=force_refresh, budget=budget)
    except CrossrefUnavailableError:
        return _scholar_without_crossref(doi, cached)
    if not crossref or not _authors_contain_allowed(crossref.authors, crossref.author_families):
        if not crossref:
            reason = _NO_CROSSREF_METADATA
            logger.warning("Google Scholar 401 for DOI %s: %s", doi, reason)
        else:
            reason = "Author not in allowlist (Rummer, Bergseth, or Wu required)"
            logger.warning(
                "Google Scholar 401 for DOI %s: %s. Crossref authors: %s",
                doi,
                reason,
                (crossref.authors or [])[:10],
            )
        result_code = FETCH_RESULT_AUTHOR_NOT_ALLOWED if crossref else FETCH_RESULT_NOT_FOUND
        fetched_at = _write_cache(
            doi,
            "scholar",
            {
                "found": False,
                "citations": None,
                "error_reason": reason,
                "crossref_checked": True,
                "last_fetched_result": result_code,
            },
            previous_cached=cached if cached is not None else None,
        )
        return ScholarCitationsResult(
            doi=doi,
            citations=None,
            found=False,
            last_fetch=fetched_at,
            last_fetched_result=result_code,
            error_reason=reason,
        )

    headers = {
        "User-Agent": USER_AGENT,
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        "Accept-Language": "en-US,en;q=0.9",
        "Referer": "https://scholar.google.com/",
    }

    title = plain_title(crossref.title or "") or None
    blocked = "Google Scholar blocked requests on all proxies (CAPTCHA/IP block)"
    try:
        # 1. Search by DOI (try each proxy in turn if one is offline or blocked)
        result = _scholar_search_with_proxy_retries(doi, headers, title, budget)
        # 2. If the article was not among the DOI results, search by publication title
        if result is not None and result[0] is None and title:
            result = _scholar_search_with_proxy_retries(title, headers, title, budget)
    except BudgetExceeded as e:
        logger.warning("Google Scholar lookup ran out of time for DOI %s: %s", doi, e)
        return _keep_previous_scholar(
            doi,
            cached,
            FETCH_RESULT_ERROR,
            "Google Scholar lookup ran out of time; any citation count is from an earlier lookup",
        )

    if result is None:
        # Scholar blocked on all proxies; Crossref already passed so found=True
        return _keep_previous_scholar(doi, cached, FETCH_RESULT_BLOCKED, blocked)
    citations = result[0]
    if citations is None:
        # Scholar does not list it: keep any earlier count, with no warning to retry daily
        logger.info("Google Scholar has no matching result for DOI %s", doi)
        return _keep_previous_scholar(doi, cached, FETCH_RESULT_NOT_FOUND)
    fetched_at = _write_cache(
        doi,
        "scholar",
        {"found": True, "citations": citations, "last_fetched_result": FETCH_RESULT_SUCCESS},
    )
    return ScholarCitationsResult(
        doi=doi,
        citations=citations,
        found=True,
        last_fetch=fetched_at,
        last_successful_fetch=fetched_at,
        last_fetched_result=FETCH_RESULT_SUCCESS,
    )


@dataclass
class CrossrefResult:
    """Result of fetching Crossref works API for the public endpoint."""

    doi: str
    found: bool
    data: dict | None = None  # Full Crossref API response (status, message-type, message)
    last_fetch: str | None = None
    last_successful_fetch: str | None = None
    last_fetched_result: str | None = None  # success | not_found | error
    error_reason: str | None = None


def fetch_crossref_for_api(
    doi: str, force_refresh: bool = False, budget: TimeBudget | None = None
) -> CrossrefResult:
    """
    Fetch Crossref works API data for a DOI. Cached for 1 month.
    Returns the full API response (status, message-type, message) for the /crossref/<doi> endpoint.
    """
    doi = normalize_doi(doi)
    cached, expired = _read_cache(doi, "crossref")
    if not force_refresh and cached is not None and not expired:
        return CrossrefResult(
            doi=doi,
            found=cached.get("found", True),
            data=cached.get("data"),
            last_fetch=_last_fetch_from_cache(cached, doi, "crossref"),
            last_successful_fetch=cached.get("last_successful_fetch"),
            last_fetched_result=cached.get("last_fetched_result"),
            error_reason=cached.get("error_reason"),
        )
    try:
        raw = _request_crossref(doi, force_refresh, budget)
        result_code = FETCH_RESULT_NOT_FOUND
        cache_seconds = CACHE_SECONDS_CROSSREF
    except CrossrefUnavailableError:
        raw = None
        result_code = FETCH_RESULT_ERROR
        cache_seconds = CACHE_SECONDS_BLOCKED_OR_WARNING
        if _has_crossref_data(cached):
            fetched_at = _write_cache(
                doi,
                "crossref",
                {"found": True, "data": cached["data"], "last_fetched_result": result_code},
                cache_seconds=cache_seconds,
                previous_cached=cached,
            )
            return CrossrefResult(
                doi=doi,
                found=True,
                data=cached["data"],
                last_fetch=fetched_at,
                last_successful_fetch=cached.get("last_successful_fetch"),
                last_fetched_result=result_code,
            )

    if raw is None:
        if result_code == FETCH_RESULT_ERROR:
            cache_seconds = CACHE_SECONDS_UNAVAILABLE
        reason = "Crossref API error or DOI not found"
        fetched_at = _write_cache(
            doi,
            "crossref",
            {
                "found": False,
                "data": None,
                "error_reason": reason,
                "last_fetched_result": result_code,
            },
            cache_seconds=cache_seconds,
            previous_cached=cached,
        )
        return CrossrefResult(
            doi=doi,
            found=False,
            data=None,
            last_fetch=fetched_at,
            last_fetched_result=result_code,
            error_reason=reason,
        )

    fetched_at = _write_cache(
        doi,
        "crossref",
        {"found": True, "data": raw, "last_fetched_result": FETCH_RESULT_SUCCESS},
        cache_seconds=CACHE_SECONDS_CROSSREF,
    )
    return CrossrefResult(
        doi=doi,
        found=True,
        data=raw,
        last_fetch=fetched_at,
        last_successful_fetch=fetched_at,
        last_fetched_result=FETCH_RESULT_SUCCESS,
    )
