#!/usr/bin/env python3
"""Orchestrate scholar data fetch: author, coauthors, publications, DOI, impact factor."""

import argparse
import logging
import sys
import time
from datetime import datetime
from typing import Callable

import src.cache_config  # noqa: F401 - configure HTTP cache before any requests
from src import journal_impact_factor
from src.checkpoint import Checkpoint
from src.config import Config
from src.crossref_details import (
    CrossrefFallback,
    is_conference_venue,
    merge_stored,
    set_standardised_authors,
)
from src.doi_resolver import resolve_doi_for_publication
from src.excluded_dois import drop_excluded, load_exclusions
from src.logging_config import setup_logging
from src.output import checkpoint_path_by_id, is_fresh, load_author_by_id, save_author_by_id
from src.publication_merge import (
    is_suspicious_shrink,
    match_previous,
    unique_publications,
    with_listing_fields,
)
from src.scholar_block import ScholarBlockedError
from src.scholar_fetcher import fetch_profile, fill_coauthor, fill_publication
from src.time_limit import TimeLimitExceeded, time_limit

log = logging.getLogger(__name__)

_DOI_FIELDS = ("doi", "doi_link", "doi_short", "doi_short_link", "doi_resolved_link")
# Check pages in a row after which no more pages of that kind are requested
_BLOCKS_BEFORE_STOPPING = 3


def _journal_name(bib: dict) -> str:
    journal = str(bib.get("journal") or "").strip().lower()
    return "" if journal == "null" else journal


def _enrich_publication(pub: dict, author_name: str, previous_pub: dict | None) -> dict:
    """Add standardised authors and DOI fields to a freshly filled publication."""
    bib = pub.setdefault("bib", {})
    set_standardised_authors(pub)

    if is_conference_venue(_journal_name(bib)):
        pub.update(dict.fromkeys(_DOI_FIELDS, ""))
        return pub

    prev = previous_pub or {}
    stored = {key: prev.get(key) or "" for key in _DOI_FIELDS}
    try:
        # The resolver reuses good stored values without requests, retries blank
        # ones and corrects a stored DOI that doi.org does not know.
        doi_res = resolve_doi_for_publication(
            pub.get("pub_url", ""),
            bib.get("title", ""),
            author_name.split()[-1] if author_name else "",
            **{f"previous_{key}": value or None for key, value in stored.items()},
        )
    except Exception as e:
        log.warning("DOI resolution failed for %s: %s", bib.get("title"), e)
        doi_res = stored

    pub.update({key: doi_res.get(key) or "" for key in _DOI_FIELDS})
    return pub


def _blocked_publication(
    fallback: CrossrefFallback, item: dict, previous_pub: dict | None
) -> tuple[dict, bool]:
    """The record for a publication whose page is blocked, and False if it is incomplete."""
    record, complete = fallback.complete(item, previous_pub)
    if record.get("doi"):
        # Looks up only the links that are blank; a stored or Crossref DOI needs no search
        record = _enrich_publication(record, fallback.scholar_name, record)
    else:
        # Not _enrich_publication: without a DOI it would search Google for one
        record = {**dict.fromkeys(_DOI_FIELDS, ""), **record}
        if record["bib"].get("author"):
            set_standardised_authors(record)
    return record, complete


def _stored_impact_factors(publications: list) -> dict[str, str]:
    """Impact factors already in the served file, for when the sheet cannot be read."""
    stored = {}
    for pub in publications:
        bib = pub.get("bib") or {}
        if _journal_name(bib) and bib.get("impact_factor"):
            stored[_journal_name(bib)] = bib["impact_factor"]
    return stored


def _apply_impact_factors(publications: list, previous_pubs: list) -> None:
    """Set ``bib.impact_factor``, adding journals the sheet does not know about yet."""
    try:
        sheet = journal_impact_factor.load_impact_factor()
    except Exception as e:
        log.warning("Could not load impact factors: %s", e)
        sheet = {}
    log.info("Loaded %d impact factors", len(sheet))
    factors = dict(sheet) or _stored_impact_factors(previous_pubs)

    for pub in publications:
        bib = pub.setdefault("bib", {})
        journal = _journal_name(bib)
        if is_conference_venue(journal):
            bib["impact_factor"] = ""
        elif journal:
            if sheet and journal not in factors:
                try:
                    journal_impact_factor.add_impact_factor(journal, "")
                except Exception as e:
                    log.warning("Could not add %s to the impact factor sheet: %s", journal, e)
                factors[journal] = ""  # add each journal once
            bib["impact_factor"] = factors.get(journal, "")


def _collect(
    section: str,
    listing: list[dict],
    id_key: str,
    fill: Callable[[dict, dict | None], dict],
    blocked: Callable[[dict, dict | None], tuple[dict, bool]],
    previous: list[dict | None],
    checkpoint: Checkpoint,
    delay: float,
) -> tuple[list[dict], int]:
    """Return one record per listing entry, in listing order, and how many could not be fetched.

    Entries without Scholar details are requested first, so that the pages Google allows
    before blocking are not spent on the same ones every run.

    A failed entry keeps its stored record (or stays as listed) and is not
    checkpointed, so the next run tries it again. An entry whose page is blocked
    comes from ``blocked`` and is not checkpointed either. After repeated blocks no
    more pages are requested.
    """
    entries = list(zip(listing, previous))
    records: list[dict] = [{}] * len(entries)
    failed, blocks = 0, 0
    order = sorted(range(len(entries)), key=lambda i: bool((entries[i][1] or {}).get("filled")))
    for number, index in enumerate(order, start=1):
        item, prev = entries[index]
        key = item.get(id_key)
        done = checkpoint.get(section, key)
        if done is not None:
            records[index] = with_listing_fields(done, item)
            continue
        label = item.get("name") or (item.get("bib") or {}).get("title")
        is_blocked = blocks >= _BLOCKS_BEFORE_STOPPING
        if not is_blocked:
            log.info("Fetching %s %d/%d: %s", section, number, len(listing), label)
            try:
                record = fill(item, prev)
            except ScholarBlockedError as e:
                log.info("%s", e)
                is_blocked = True
                blocks += 1
                if blocks == _BLOCKS_BEFORE_STOPPING:
                    log.warning(
                        "Google is blocking the pages of %s; not requesting any more this run",
                        section,
                    )
            except Exception as e:
                log.warning("Could not fetch %s: %s", label, e)
                blocks = 0
                failed += 1
                if prev is not None:
                    record = with_listing_fields(prev, item)
                elif section == "publications":
                    record = {**item, **dict.fromkeys(_DOI_FIELDS, "")}
                else:
                    record = item
            else:
                blocks = 0
                checkpoint.put(section, key, record)
        if is_blocked:
            try:
                record, complete = blocked(item, prev)
            except Exception as e:
                log.warning("Could not complete %s: %s", label, e)
                record, complete = merge_stored(item, prev), False
            failed += not complete
        records[index] = record
        time.sleep(delay)
    return records, failed


def _fetch(
    config: Config, previous: dict, checkpoint: Checkpoint
) -> tuple[dict, int, int, bool] | None:
    """Fetch the profile and every record on it.

    Returns the author, the numbers of failed publications and coauthors, and whether
    Crossref failed for most publications that needed it; or ``None`` if nothing may be
    published.
    """
    log.info("Fetching author profile (may encounter CAPTCHA in Docker)")
    try:
        author = fetch_profile(config.scholar_id)
    except Exception as e:
        log.exception("Fetch failed: %s", e)
        return None

    excluded = load_exclusions(config.scholar_data_dir)
    listing = drop_excluded(unique_publications(author.get("publications")), excluded)
    previous_pubs = drop_excluded(unique_publications(previous.get("publications")), excluded)
    if is_suspicious_shrink(len(previous_pubs), len(listing)):
        if not config.allow_publication_shrink:
            log.error(
                "Scholar listed %d publications but %d are stored; keeping the stored data. "
                "If the removals are real, run once with ALLOW_PUBLICATION_SHRINK=1.",
                len(listing),
                len(previous_pubs),
            )
            return None

    def fill_pub(item: dict, prev: dict | None) -> dict:
        return _enrich_publication(fill_publication(item), author.get("name", ""), prev)

    fallback = CrossrefFallback(author.get("name", ""))

    # Publications first: coauthors matter less.
    publications, failed_pubs = _collect(
        "publications",
        listing,
        "author_pub_id",
        fill_pub,
        lambda item, prev: _blocked_publication(fallback, item, prev),
        match_previous(listing, previous.get("publications")),
        checkpoint,
        config.publication_delay_seconds,
    )

    if fallback.lookups:
        log.info(
            "Asked Crossref about %d publications without details; %d could not be checked",
            fallback.lookups,
            fallback.failed,
        )

    coauthors = author.get("coauthors", [])
    stored = {c.get("scholar_id"): c for c in previous.get("coauthors") or []}
    failed_coauthors = 0
    if is_suspicious_shrink(len(stored), len(coauthors)) and not config.allow_publication_shrink:
        log.warning("Coauthor list looks truncated; keeping the stored one")
        coauthors = previous["coauthors"]
    else:
        coauthors, failed_coauthors = _collect(
            "coauthors",
            coauthors,
            "scholar_id",
            lambda item, prev: fill_coauthor(item),
            lambda item, prev: (merge_stored(item, prev), True),
            [stored.get(c.get("scholar_id")) for c in coauthors],
            checkpoint,
            config.coauthor_delay_seconds,
        )

    # Listed entries have no DOI yet, and a removal can happen while a run is going.
    author["publications"] = drop_excluded(publications, load_exclusions(config.scholar_data_dir))
    author["coauthors"] = coauthors
    crossref_failed = fallback.failed * 2 > fallback.lookups
    return author, failed_pubs, failed_coauthors, crossref_failed


def _scrape(config: Config, previous: dict) -> int:
    """Fetch everything, then publish once. Returns the exit code."""
    scholar_id, data_dir = config.scholar_id, config.scholar_data_dir
    started_at = datetime.now().isoformat()
    published_at = previous.get("last_fetched")
    checkpoint = Checkpoint(checkpoint_path_by_id(scholar_id, data_dir), started_at, published_at)

    try:
        with time_limit(config.scrape_timeout_seconds):
            fetched = _fetch(config, previous, checkpoint)
            if fetched is not None:
                # Also limited: the Sheets client has no timeout of its own.
                stored_pubs = unique_publications(previous.get("publications"))
                _apply_impact_factors(fetched[0]["publications"], stored_pubs)
    except TimeLimitExceeded:
        log.error(
            "Stopped after %gs (SCRAPE_TIMEOUT_SECONDS); the next run continues from %s",
            config.scrape_timeout_seconds,
            checkpoint.path,
        )
        return 1
    if fetched is None:
        return 1
    author, failed_pubs, failed_coauthors, crossref_failed = fetched
    publications, coauthors = author["publications"], author["coauthors"]

    largely_failed = (
        crossref_failed
        or failed_pubs * 2 > len(publications)
        or failed_coauthors * 2 > len(coauthors)
    )
    log.info(
        "%d of %d publications and %d of %d coauthors could not be fetched",
        failed_pubs,
        len(publications),
        failed_coauthors,
        len(coauthors),
    )
    if largely_failed and not previous.get("publications"):
        log.error("Most fetches failed and there is no stored data; nothing published")
        return 1

    # The start time, so a long run does not make tomorrow's run look unnecessary.
    # A largely failed run is not a completed one and keeps the old value.
    last_fetched = published_at if largely_failed else started_at
    if last_fetched:
        author["last_fetched"] = last_fetched
    out_path = save_author_by_id(author, scholar_id, data_dir, bump_last_fetched=False)
    log.info("Author data written to %s", out_path)
    if largely_failed:
        log.error("Most fetches failed; the next run will retry them")
        return 1
    checkpoint.delete()
    return 0


def run(scholar_id: str, config: Config | None = None) -> int:
    """Run the full scholar fetch pipeline. Returns exit code."""
    if config is None:
        config = Config(scholar_id=scholar_id)

    try:
        previous = load_author_by_id(scholar_id, config.scholar_data_dir)
    except ValueError as e:
        log.error("%s", e)
        return 1
    if not isinstance(previous, dict):
        previous = {}
    else:
        log.info("Loaded previous data for %s", scholar_id)

    if is_fresh(previous.get("last_fetched"), config.fresh_data_seconds):
        log.info("Data is fresh (within %ds). Skipping fetch.", config.fresh_data_seconds)
        return 0

    return _scrape(config, previous)


def main() -> None:
    setup_logging()
    p = argparse.ArgumentParser(description="Full Google Scholar scrape for one author ID.")
    p.add_argument("scholar_id", help="Google Scholar author ID (e.g. ynWS968AAAAJ)")
    args = p.parse_args()
    try:
        config = Config(scholar_id=args.scholar_id)
        # Validate path containment before running (rejects traversal in scholar_id).
        _ = config.output_path
    except ValueError as e:
        p.error(str(e))
    sys.exit(run(args.scholar_id, config))


if __name__ == "__main__":
    main()
