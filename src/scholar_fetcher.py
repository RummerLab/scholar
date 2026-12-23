"""Fetch author, coauthors, and publications from Google Scholar (scholarly)."""

import copy
import logging
from typing import Any

from scholarly import scholarly

from .retry import with_retry
from .scholar_block import ScholarBlockedError, detect_block_pages

logger = logging.getLogger(__name__)

_retry = with_retry(max_retries=3, base_delay=5.0, give_up_on=(ScholarBlockedError,))


@_retry
def fetch_author(scholar_id: str) -> dict[str, Any]:
    """Fetch author profile by Scholar ID. Raises if not found."""
    with detect_block_pages():
        author = scholarly.search_author_id(scholar_id)
    if not author:
        raise ValueError(f"Author not found: {scholar_id}")
    return author


@_retry
def fill_author(author: dict[str, Any]) -> dict[str, Any]:
    """Fill author details (publications, citations, etc.)."""
    with detect_block_pages():
        return scholarly.fill(author)


def fetch_profile(scholar_id: str) -> dict[str, Any]:
    """Fetch the profile with its publication listing and coauthor list."""
    author = fill_author(fetch_author(scholar_id))
    logger.info(
        "Author profile received: %s (%d publications)",
        author.get("name", "Unknown"),
        len(author.get("publications", [])),
    )
    return author


# The sites read only a coauthor's name, affiliation and ID. These sections all come from the
# one profile page; "publications" and "coauthors" would add many requests per coauthor.
_COAUTHOR_SECTIONS = ("basics", "indices", "counts", "public_access")


# scholarly.fill mutates its argument, even when it then fails, so each attempt gets a copy.
@_retry
def fill_coauthor(coauthor: dict[str, Any]) -> dict[str, Any]:
    """Return a filled copy of a single coauthor."""
    with detect_block_pages():
        return scholarly.fill(copy.deepcopy(coauthor), sections=list(_COAUTHOR_SECTIONS))


@_retry
def fill_publication(pub: dict[str, Any]) -> dict[str, Any]:
    """Return a filled copy of a single publication."""
    with detect_block_pages():
        return scholarly.fill(copy.deepcopy(pub))
