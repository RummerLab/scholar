"""
Shared DOI helpers. Normalize DOIs so they are never double-encoded in URLs or cache,
and compare titles before a title-based DOI match is trusted.
"""

import html
import re
import unicodedata
from urllib.parse import unquote

# Only real tags, so that a literal "pH < 7" survives
_TAG = re.compile(r"</?[a-zA-Z][^<>]*>")
_ELLIPSIS = re.compile(r"(?:\u2026|\.\.\.)\s*$")
_SUBTITLE_SEPARATOR = re.compile(r":|\u2014|\s[-\u2013]\s")

# Shorter titles are too generic to match on a prefix (in words and characters)
_MIN_MAIN_TITLE_WORDS = 4
_MIN_PARTIAL_CHARS = 20


def normalize_doi(doi: str | None) -> str:
    """
    Return a canonical DOI string: fully unquoted, stripped, and lowercased.
    DOIs are treated case-insensitively (e.g. 10.5268/IW-3.3.550 and 10.5268/iw-3.3.550
    are the same). Use before building URLs or storing in cache.
    """
    if doi is None:
        return ""
    s = doi.strip()
    while True:
        t = unquote(s)
        if t == s:
            break
        s = t
    return s.strip().lower()


def plain_title(title: str) -> str:
    """Title with entities, tags and extra spaces removed, so that CO<sub>2</sub> reads CO2."""
    while (unescaped := html.unescape(title)) != title:
        title = unescaped
    return " ".join(_TAG.sub("", title).split())


def title_key(title: str | None) -> str:
    """Letters and digits only, ignoring case, accents, markup, spacing and punctuation."""
    decomposed = unicodedata.normalize("NFKD", plain_title(title or ""))
    return "".join(c for c in decomposed.casefold() if c.isalnum())


def titles_match(first: str | None, second: str | None) -> bool:
    """
    True if two titles name the same work: equal once normalised, one cut short with an
    ellipsis, or one without the other's subtitle.

    There is deliberately no similarity score, which would accept "Part 2" for "Part 1".
    """
    titles = [plain_title(t or "") for t in (first, second)]
    keys = [title_key(t) for t in titles]
    if not all(keys):
        return False
    if keys[0] == keys[1]:
        return True

    for short, long in (titles, titles[::-1]):
        if _ELLIPSIS.search(short):
            # A cut-off title is only ever a prefix, never a main title without its subtitle
            key = title_key(short)
            return len(key) >= _MIN_PARTIAL_CHARS and title_key(long).startswith(key)

    for short, long in (titles, titles[::-1]):
        key = title_key(short)
        separator = _SUBTITLE_SEPARATOR.search(long)
        if (
            separator
            and len(short.split()) >= _MIN_MAIN_TITLE_WORDS
            and len(key) >= _MIN_PARTIAL_CHARS
            and title_key(long[: separator.start()]) == key
        ):
            return True
    return False
