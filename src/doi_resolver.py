"""DOI lookup and resolution with retries."""

import logging
from urllib.parse import urlparse

import requests

from .doi import (
    are_urls_equal,
    correct_stored_doi,
    get_doi,
    get_doi_from_title,
    get_doi_link,
    get_doi_resolved_link,
    get_doi_short,
    get_doi_short_link,
)
from .doi_utils import normalize_doi
from .retry import with_retry

logger = logging.getLogger(__name__)


def _get_doi_impl(url: str, author: str) -> str | None:
    return get_doi(url, author)


def _get_doi_from_title_impl(title: str, author: str) -> str | None:
    return get_doi_from_title(title, author)


def _find_doi(pub_url: str, pub_title: str, author: str) -> str | None:
    """Look up by URL, then by title. A Google Scholar URL can only be found by title."""
    scholar_url = bool(pub_url) and urlparse(pub_url).hostname == "scholar.google.com"
    if scholar_url and pub_title:
        # Errors propagate, so that the caller's retries apply
        return _get_doi_from_title_impl(pub_title, author)

    if pub_url:
        try:
            if doi := _get_doi_impl(pub_url, author):
                return doi
        except Exception as e:
            logger.warning("DOI lookup failed for %s: %s", pub_url[:80], e)

    if not pub_title:
        return None
    try:
        return _get_doi_from_title_impl(pub_title, author)
    except Exception as e:
        logger.warning("DOI title search failed for %s: %s", pub_title[:60], e)
        return None


@with_retry(
    max_retries=3,
    base_delay=5.0,
    exceptions=(ConnectionError, TimeoutError, OSError, requests.RequestException),
)
def resolve_doi_for_publication(
    pub_url: str,
    pub_title: str,
    author_last_name: str,
    previous_doi: str | None = None,
    previous_doi_link: str | None = None,
    previous_doi_short: str | None = None,
    previous_doi_short_link: str | None = None,
    previous_doi_resolved_link: str | None = None,
) -> dict[str, str]:
    """Resolve DOI and related fields for a publication.

    Returns dict with keys: doi, doi_link, doi_short, doi_short_link, doi_resolved_link.
    Uses previous_* when provided to avoid redundant lookups.
    """
    result: dict[str, str] = {
        "doi": "",
        "doi_link": "",
        "doi_short": "",
        "doi_short_link": "",
        "doi_resolved_link": "",
    }

    if previous_doi:
        doi = correct_stored_doi(previous_doi)
        if doi != normalize_doi(previous_doi):
            logger.warning("Corrected stored DOI %s to %s", previous_doi, doi)
            # The stored links belong to the wrong DOI
            previous_doi_link = previous_doi_short = None
            previous_doi_short_link = previous_doi_resolved_link = None
    else:
        doi = normalize_doi(_find_doi(pub_url, pub_title, author_last_name))

    if not doi:
        logger.warning("DOI not found for %s", pub_title[:60] if pub_title else pub_url)
        return result

    result["doi"] = doi
    logger.info("DOI: %s", doi)

    doi_link = previous_doi_link or get_doi_link(doi)
    result["doi_link"] = doi_link or ""
    # A blank value may only be from an outage, so it is looked up again
    if previous_doi_resolved_link:
        result["doi_resolved_link"] = previous_doi_resolved_link
    elif doi_link:
        resolved = get_doi_resolved_link(doi)
        result["doi_resolved_link"] = resolved or ""
        if resolved and pub_url and not are_urls_equal(pub_url, resolved):
            logger.warning(
                "Resolved DOI link does not match publication URL: %s vs %s",
                pub_url[:60],
                resolved[:60],
            )

    doi_short = previous_doi_short or get_doi_short(doi)
    result["doi_short"] = doi_short or ""
    result["doi_short_link"] = (
        previous_doi_short_link or (get_doi_short_link(doi_short) if doi_short else "") or ""
    )

    return result
