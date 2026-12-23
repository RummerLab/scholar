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
from src.scholar_fetcher import fetch_profile, fill_coauthor, fill_publication
from src.standardise import standardise_authors
from src.time_limit import TimeLimitExceeded, time_limit

log = logging.getLogger(__name__)

_DOI_FIELDS = ("doi", "doi_link", "doi_short", "doi_short_link", "doi_resolved_link")


def _journal_name(bib: dict) -> str:
    journal = str(bib.get("journal") or "").strip().lower()
    return "" if journal == "null" else journal


def _journal_is_symposium_or_conference(journal: str) -> bool:
    j = (journal or "").strip().lower()
    return any(x in j for x in ["symposium", "conference", "workshop", "annual meeting"])


def _enrich_publication(pub: dict, author_name: str, previous_pub: dict | None) -> dict:
    """Add standardised authors and DOI fields to a freshly filled publication."""
    bib = pub.setdefault("bib", {})
    bib["authors_standardised"] = standardise_authors(bib.get("author", ""))

    if _journal_is_symposium_or_conference(_journal_name(bib)):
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
        if _journal_is_symposium_or_conference(journal):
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
    previous: list[dict | None],
    checkpoint: Checkpoint,
    delay: float,
) -> tuple[list[dict], int]:
    """Return one record per listing entry, and how many could not be fetched.

    A failed entry keeps its stored record (or stays as listed) and is not
    checkpointed, so the next run tries it again.
    """
    records, failed = [], 0
    for number, (item, prev) in enumerate(zip(listing, previous), start=1):
        key = item.get(id_key)
        done = checkpoint.get(section, key)
        if done is not None:
            records.append(with_listing_fields(done, item))
            continue
        label = item.get("name") or (item.get("bib") or {}).get("title")
        log.info("Fetching %s %d/%d: %s", section, number, len(listing), label)
        try:
            record = fill(item, prev)
        except Exception as e:
            log.warning("Could not fetch %s: %s", label, e)
            failed += 1
            if prev is not None:
                record = with_listing_fields(prev, item)
            elif section == "publications":
                record = {**item, **dict.fromkeys(_DOI_FIELDS, "")}
            else:
                record = item
            records.append(record)
        else:
            records.append(record)
            checkpoint.put(section, key, record)
        time.sleep(delay)
    return records, failed


def _fetch(config: Config, previous: dict, checkpoint: Checkpoint) -> tuple[dict, int, int] | None:
    """Fetch the profile and every record on it.

    Returns the author and the numbers of failed publications and coauthors, or
    ``None`` if nothing may be published.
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

    # Publications first: coauthors matter less.
    publications, failed_pubs = _collect(
        "publications",
        listing,
        "author_pub_id",
        fill_pub,
        match_previous(listing, previous.get("publications")),
        checkpoint,
        config.publication_delay_seconds,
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
            [stored.get(c.get("scholar_id")) for c in coauthors],
            checkpoint,
            config.coauthor_delay_seconds,
        )

    # Listed entries have no DOI yet, and a removal can happen while a run is going.
    author["publications"] = drop_excluded(publications, load_exclusions(config.scholar_data_dir))
    author["coauthors"] = coauthors
    return author, failed_pubs, failed_coauthors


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
    author, failed_pubs, failed_coauthors = fetched
    publications, coauthors = author["publications"], author["coauthors"]

    largely_failed = failed_pubs * 2 > len(publications) or failed_coauthors * 2 > len(coauthors)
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
