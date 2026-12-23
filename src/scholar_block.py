"""Recognise Google Scholar's "Verifying" check page, so it is not mistaken for a bad page."""

from contextlib import contextmanager
from typing import Any, Iterator
from unittest.mock import patch

from scholarly._navigator import Navigator

_BLOCK_TEXTS = (
    "please wait while we verify your session",
    "unusual traffic from your computer network",
)
# Present on real publication and profile pages, whose text could quote the above
_CONTENT_IDS = ("gsc_oci_title", "gsc_prf_in")


class ScholarBlockedError(Exception):
    """Google answered with a check page. Retrying only makes the block longer."""


def is_block_page(soup: Any) -> bool:
    if any(soup.find(id=element_id) for element_id in _CONTENT_IDS):
        return False
    title = soup.title.get_text().strip().lower() if soup.title else ""
    if title.startswith("verifying"):
        return True
    text = soup.get_text(" ").lower()
    return any(marker in text for marker in _BLOCK_TEXTS)


@contextmanager
def detect_block_pages() -> Iterator[None]:
    """Make scholarly raise ``ScholarBlockedError`` instead of failing to parse a check page.

    scholarly does not expose the pages it parses, so its (singleton) navigator is wrapped.
    """
    navigator = Navigator()
    get_soup = navigator._get_soup

    def checked(url: str) -> Any:
        soup = get_soup(url)
        # A publication's mandates page is optional: keep the details already parsed
        if "view_mandate" not in url and is_block_page(soup):
            raise ScholarBlockedError(f"Google Scholar asked for verification: {url}")
        return soup

    with patch.object(navigator, "_get_soup", checked):
        yield
