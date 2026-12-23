"""Publication details from Crossref, for publications whose Scholar page is blocked.

Nothing is guessed: a work is used only if its title, author, year, venue and kind all
agree with what the profile listing says, and only one work does.
"""

import copy
import re
from typing import Any

from .crossref import (
    CrossrefUnavailableError,
    find_work_by_title,
    get_crossref_works_response,
    is_recent_miss,
    work_title_matches,
)
from .doi_utils import normalize_doi, plain_title, title_key
from .publication_merge import with_listing_fields
from .standardise import format_name, standardise_authors

# Stop asking after this many failures in a row, so an outage does not take hours
MAX_CONSECUTIVE_FAILURES = 5

_CONFERENCE_WORDS = ("symposium", "conference", "workshop", "annual meeting")
_PREPRINT_VENUE = re.compile(r"rxiv|preprint|research square|ssrn", re.IGNORECASE)
_NOT_PUBLICATIONS = {"component", "dataset", "grant", "journal", "journal-issue", "peer-review"}
_YEAR_FIELDS = ("issued", "published", "published-print", "published-online", "posted")
_JATS_BLOCK = re.compile(r"</?jats:(?:p|sec|title|list|list-item)\b[^>]*>")


def is_conference_venue(venue: str) -> bool:
    return any(word in (venue or "").lower() for word in _CONFERENCE_WORDS)


def _clean(value: Any) -> str:
    """Plain text on one line: Crossref sends entities, markup and line breaks."""
    if isinstance(value, list):
        value = value[0] if value else ""
    return plain_title(_JATS_BLOCK.sub(" ", str(value or "")))


def _split_citation(citation: str) -> tuple[str, str]:
    """A listing's "Journal 20 (4), 1055-1066, 2014" as (venue, volume)."""
    text = re.sub(r",?\s*\b(?:19|20)\d\d$", "", (citation or "").strip())
    venue = re.split(r"\s+(?=\d)|,\s*(?=\d)", text, maxsplit=1)[0].strip(" ,")
    volume = re.match(r"\s+(\d+)(?![\d.\-\u2013])", text[len(venue) :])
    if venue.lower() in ("null", "na"):  # Scholar's placeholders
        venue = ""
    return venue, volume.group(1) if volume else ""


def _venue_key(venue: str) -> str:
    venue = _clean(venue).replace("&", " and ")
    return title_key(re.sub(r"^the\s+", "", venue, flags=re.IGNORECASE))


def _venue_agrees(venue: str, work: dict[str, Any]) -> bool:
    names = [*(work.get("container-title") or []), *(work.get("short-container-title") or [])]
    if not venue or not names:
        return True
    # Scholar often lists only the publisher of a book or chapter: "Elsevier" for "Elsevier BV"
    is_book = str(work.get("type")).startswith("book")
    if is_book and _venue_key(work.get("publisher")).startswith(_venue_key(venue)):
        return True
    truncated = venue.endswith(("\u2026", "..."))
    wanted = _venue_key(venue)
    keys = [_venue_key(name) for name in names]
    if truncated:
        return len(wanted) >= 10 and any(key.startswith(wanted) for key in keys)
    return wanted in keys


def _has_scholar(work: dict[str, Any], scholar_name: str) -> bool:
    """An author with the scholar's family name (in full) and first initial."""
    names = scholar_name.split()
    if not names:
        return False
    # "A van der Meulen" may be filed under "Meulen" or "van der Meulen"
    families = {title_key(" ".join(names[i:])) for i in range(1, len(names))}
    families.add(title_key(names[-1]))
    initial = title_key(names[0])[:1]
    return any(
        title_key(author.get("family")) in families
        and title_key(author.get("given"))[:1] in ("", initial)
        for author in work.get("author") or []
        if isinstance(author, dict)
    )


def _years(work: dict[str, Any]) -> set[int]:
    years = set()
    for field in _YEAR_FIELDS:
        try:
            years.add(int(work[field]["date-parts"][0][0]))
        except (KeyError, IndexError, TypeError, ValueError):
            pass
    return years


def choose_work(
    works: list[dict[str, Any]], title: str, year: int | None, citation: str, scholar_name: str
) -> dict[str, Any] | None:
    """The one work that is this listing entry, or ``None``."""
    venue, volume = _split_citation(citation)
    preprint = bool(_PREPRINT_VENUE.search(venue))
    candidates = [
        work
        for work in works
        if work.get("DOI")
        and work.get("type") not in _NOT_PUBLICATIONS
        and work_title_matches(work, title)
        and _has_scholar(work, scholar_name)
        and (year is None or any(abs(year - other) <= 1 for other in _years(work)))
        and (not volume or str(work.get("volume") or volume) == volume)
    ]
    if preprint:
        candidates = [work for work in candidates if work.get("type") == "posted-content"]
    else:
        published = [work for work in candidates if work.get("type") != "posted-content"]
        # A preprint is not the version a journal citation names
        candidates = [
            w for w in published or ([] if venue else candidates) if _venue_agrees(venue, w)
        ]

    # Exact titles outrank shortened ones, and the listed year outranks a neighbouring one
    for narrow in (
        lambda w: title_key(title) in [title_key(_clean(t)) for t in w.get("title") or []],
        lambda w: year in _years(w),
    ):
        candidates = [work for work in candidates if narrow(work)] or candidates
    if len({normalize_doi(work["DOI"]) for work in candidates}) != 1:
        return None
    return candidates[0]


def _author_string(authors: list[dict[str, Any]]) -> str:
    """Authors the way scholarly writes them: "Jodie L Rummer and C. S. Couturier"."""
    names = []
    for author in authors:
        given = re.sub(r"\.(?=\w)", ". ", _clean(author.get("given")))
        family = _clean(author.get("family"))
        name = f"{given} {family}".strip() if family else _clean(author.get("name"))
        if not name:
            return ""  # an incomplete list would be worse than none
        names.append(name.replace(" and ", " & "))
    return " and ".join(names)


def _standardised_names(authors: list[dict[str, Any]]) -> str:
    """From Crossref's separate names: "Ingrid Van Putten" alone would split wrongly."""
    return ", ".join(
        format_name(_clean(author.get("family")), _clean(author.get("given")))
        if author.get("family")
        else _clean(author.get("name"))
        for author in authors
    )


def set_standardised_authors(record: dict[str, Any]) -> None:
    """Derive ``bib.authors_standardised``, unless it was built from Crossref's parts."""
    bib = record["bib"]
    if record.get("authors_source") != "crossref" or not bib.get("authors_standardised"):
        bib["authors_standardised"] = standardise_authors(bib.get("author", ""))


def _set_names_from_work(record: dict[str, Any], work: dict[str, Any]) -> None:
    """Only if the record's authors are this work's, in this order."""
    authors = work.get("author") or []
    if authors and record["bib"].get("author") == _author_string(authors):
        record["bib"]["authors_standardised"] = _standardised_names(authors)
        record["authors_source"] = "crossref"


def _bib_from_work(work: dict[str, Any]) -> dict[str, str]:
    kind = work.get("type")
    container = _clean(work.get("container-title"))
    pages = _clean(work.get("page")) or _clean(work.get("article-number"))
    first, _, last = pages.partition("-")
    bib = {
        "author": _author_string(work.get("author") or []),
        "volume": _clean(work.get("volume")),
        "number": _clean(work.get("issue")),
        "pages": first if first == last else pages,
        "publisher": _clean(work.get("publisher")),
        "abstract": re.sub(r"^Abstract\s+", "", _clean(work.get("abstract"))),
    }
    if kind == "journal-article":
        bib["journal"] = container
    elif kind == "proceedings-article":
        bib["conference"] = container
    elif kind == "posted-content":
        institution = work.get("institution") or [{}]
        bib["journal"] = _clean(institution[0].get("name"))
    return {key: value for key, value in bib.items() if value}


def _publication_url(work: dict[str, Any]) -> str:
    primary = ((work.get("resource") or {}).get("primary") or {}).get("URL")
    for url in (primary, work.get("URL")):
        if str(url or "").startswith(("https://", "http://")):
            return str(url)
    return f"https://doi.org/{work['DOI']}"


def _listing_year(bib: dict[str, Any]) -> int | None:
    year = str(bib.get("pub_year") or "").strip()
    return int(year) if year.isdigit() else None


def merge_stored(listed: dict[str, Any], stored: dict[str, Any] | None) -> dict[str, Any]:
    """The stored record, else the listing entry, with what the listing says now."""
    record = with_listing_fields(stored if stored is not None else listed, listed)
    if stored is not None and "bib" in listed:  # coauthors have none
        current = copy.deepcopy(listed["bib"])
        kept = {key: value for key, value in (stored.get("bib") or {}).items() if value}
        record["bib"] = current | kept
        # A record with neither a Scholar page nor Crossref details is only an old listing
        if not stored.get("filled") and stored.get("details_source") != "crossref":
            if _is_truncated(current.get("title")):
                current.pop("title")
            record["bib"] |= {key: value for key, value in current.items() if value}
    return record


def _is_truncated(title: Any) -> bool:
    return str(title or "").endswith(("\u2026", "..."))


def _listing_changed(listed: dict[str, Any], stored: dict[str, Any] | None) -> bool:
    """
    True if a record completed from Crossref was matched to a listing that now says
    something else, such as the journal version of what was a preprint.
    """
    if not stored or stored.get("filled") or stored.get("details_source") != "crossref":
        return False
    now, then = listed.get("bib") or {}, stored.get("bib") or {}
    if any(str(now.get(key) or "") != str(then.get(key) or "") for key in ("citation", "pub_year")):
        return True
    title = now.get("title")
    return not _is_truncated(title) and title_key(title) != title_key(then.get("title"))


class CrossrefFallback:
    """Fill what is missing from blocked publications, counting what Crossref could not answer."""

    def __init__(self, scholar_name: str) -> None:
        self.scholar_name = scholar_name
        # Publications without stored details that needed Crossref, and how many it failed
        self.lookups = 0
        self.failed = 0
        self._failures_in_a_row = 0

    def complete(
        self, listed: dict[str, Any], stored: dict[str, Any] | None
    ) -> tuple[dict[str, Any], bool]:
        """Return the record to publish, and False if it needed Crossref and could not ask."""
        record = merge_stored(listed, stored)
        if _listing_changed(listed, stored):
            # Replace the old match as a whole or not at all, so versions are never mixed
            matched = merge_stored(listed, None)
            matched.setdefault("bib", {})
            self._look_up(listed, matched, has_details=True)
            return (matched if matched.get("doi") else record), True

        has_details = bool(record.setdefault("bib", {}).get("author"))
        if has_details and record.get("doi"):
            self._correct_names(record)
            return record, True
        return record, self._look_up(listed, record, has_details)

    def _correct_names(self, record: dict[str, Any]) -> None:
        """For records completed before the names were built from Crossref's parts."""
        if (
            record.get("details_source") != "crossref"
            or record.get("filled")  # the authors are from Scholar
            or record.get("authors_source")
            or self._failures_in_a_row >= MAX_CONSECUTIVE_FAILURES
        ):
            return
        try:
            response = get_crossref_works_response(record["doi"])
        except CrossrefUnavailableError:
            self._failures_in_a_row += 1
            return
        self._failures_in_a_row = 0
        _set_names_from_work(record, (response or {}).get("message") or {})

    def _look_up(self, listed: dict[str, Any], record: dict[str, Any], has_details: bool) -> bool:
        """Fill ``record`` from Crossref. False if it has no details and could not ask."""
        bib = listed.get("bib") or {}
        title = str(bib.get("title") or "")
        citation = str(bib.get("citation") or "")
        year = _listing_year(bib)
        stored_venue = str(record["bib"].get("journal") or "")
        family = self.scholar_name.split()[-1] if self.scholar_name else ""
        context = f"{year}|{citation}"
        if (
            not title
            or not family
            or is_conference_venue(_split_citation(citation)[0])
            or is_conference_venue(stored_venue)
            or is_recent_miss(title, family, context)
        ):
            return True

        def choose(works: list[dict[str, Any]]) -> dict[str, Any] | None:
            work = choose_work(works, title, year, citation, self.scholar_name)
            if work and stored_venue and not _venue_agrees(stored_venue, work):
                return None
            return work

        self.lookups += not has_details
        try:
            if self._failures_in_a_row >= MAX_CONSECUTIVE_FAILURES:
                raise CrossrefUnavailableError("not asked after repeated failures")
            work = find_work_by_title(title, family, context, choose)
        except CrossrefUnavailableError:
            self._failures_in_a_row += 1
            self.failed += not has_details
            return has_details
        self._failures_in_a_row = 0
        if work is not None:
            _fill_gaps(record, work)
        return True


def _fill_gaps(record: dict[str, Any], work: dict[str, Any]) -> None:
    """Add what the work knows and the record lacks. Existing values are never replaced."""
    doi = normalize_doi(work["DOI"])
    if record.get("doi") and normalize_doi(record["doi"]) != doi:
        return  # a different version: none of it belongs to this record

    bib = record["bib"]
    added = {key: value for key, value in _bib_from_work(work).items() if not bib.get(key)}
    bib.update(added)
    title = _clean(work.get("title"))
    if str(bib.get("title", "")).endswith(("\u2026", "...")) and title:
        bib["title"] = title
    # scholarly's filled records hold the year as a number
    if (year := _listing_year(bib)) is not None:
        bib["pub_year"] = year
    elif years := _years(work):
        bib["pub_year"] = min(years)
    record["doi"] = record.get("doi") or doi
    record["pub_url"] = record.get("pub_url") or _publication_url(work)
    if added:
        record["details_source"] = "crossref"
    if "author" in added:
        _set_names_from_work(record, work)
