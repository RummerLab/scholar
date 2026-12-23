"""Google's check page on publication pages: detection, Crossref fallback and completion.

The check page goes through scholarly's real parser; no request leaves the process.
"""

import logging
from datetime import datetime, timedelta
from types import SimpleNamespace
from urllib.parse import quote

import pytest
import requests
from scholarly import scholarly
from scholarly._navigator import Navigator
from scholarly.data_types import PublicationSource
from scholarly.publication_parser import PublicationParser

from src import crossref as cr
from src import crossref_details, scholar_fetcher
from src.scholar_block import ScholarBlockedError, detect_block_pages
from tests.test_scrape_pipeline import SCHOLAR_ID, FakeDoiOrg, FakeScholarly, pipeline  # noqa: F401

CHECK_PAGE = (
    "<html><head><title>Verifying...</title></head><body><div>"
    "<h1>Verifying your request...</h1><p>Please wait while we verify your session.</p>"
    "</div></body></html>"
)

TITLES = {
    "A": "Elevated carbon dioxide enhances aerobic scope of a coral reef fish",
    "B": "Life on the edge: thermal optima for aerobic scope of equatorial reef fishes",
    "C": "Ocean acidification does not affect the physiology of rainbowfish",
    "D": "Thermal acclimation of tropical coral reef fishes to global heat waves",
    "E": "Biological responses of sharks to a warming and acidifying ocean",
}


def entry(key, cites=1, year="2014", citation=None, title=None):
    """A profile listing row, as scholarly builds it."""
    bib = {"title": title or TITLES[key], "citation": citation or f"Journal J 1 (2), 3-9, {year}"}
    if year:
        bib["pub_year"] = year
    return {
        "container_type": "Publication",
        "source": PublicationSource.AUTHOR_PUBLICATION_ENTRY,
        "filled": False,
        "author_pub_id": key,
        "num_citations": cites,
        "bib": bib,
    }


def work(key="A", doi=None, year=2014, family="Rummer", given="Jodie L.", **fields):
    """A Crossref search item."""
    doi = doi or f"10.1234/{key.lower()}"
    return {
        "DOI": doi,
        "type": "journal-article",
        "title": [TITLES[key]],
        "container-title": ["Journal J"],
        "author": [{"given": given, "family": family}, {"given": "C. S.", "family": "Other"}],
        "issued": {"date-parts": [[year, 3]]},
        "volume": "1",
        "issue": "2",
        "page": "3-9",
        "publisher": "Wiley",
        "abstract": "<jats:title>Abstract</jats:title><jats:p>Warm  &amp; acidic.</jats:p>",
        "URL": f"https://doi.org/{doi}",
        "resource": {"primary": {"URL": f"https://publisher.test/{key}"}},
    } | fields


class BlockedScholarly(FakeScholarly):
    """A profile that lists fine while every publication page is the check page."""

    def __init__(self):
        super().__init__()
        self.rows = [entry("A", 10), entry("B", 5), entry("C", 1)]
        self.blocked = True
        self.blocked_coauthors = False

    def fill(self, obj, sections=None):
        if obj.get("scholar_id") == SCHOLAR_ID:
            obj = super().fill(obj)
            obj["publications"] = [{**row, "bib": dict(row["bib"])} for row in self.rows]
            return obj
        if "author_pub_id" in obj:
            if not self.blocked:
                return super().fill(obj)
            self.calls.append(obj["author_pub_id"])
            return PublicationParser(Navigator()).fill(obj)
        if self.blocked_coauthors:
            self.calls.append(obj["scholar_id"])
            return Navigator()._get_soup(f"/citations?user={obj['scholar_id']}")
        return super().fill(obj)


class FakeCrossref:
    def __init__(self, monkeypatch, tmp_path):
        self.works = []
        self.down = False
        self.searches = []
        monkeypatch.setattr(cr, "_CACHE_ROOT", str(tmp_path / "cache"))
        monkeypatch.setattr(cr, "_crossref_title_cache", None)
        monkeypatch.setattr(cr._crossref_session, "get", self.get)

    def get(self, url, params=None, **_kwargs):
        self.searches.append((params or {}).get("query.title", url))
        if self.down:
            raise requests.ConnectionError("down")
        if params is None:  # one work, by DOI
            message = next(w for w in self.works if url.endswith(quote(w["DOI"], safe="")))
        else:
            message = {"items": self.works}
        body = {"status": "ok", "message": message}
        return SimpleNamespace(ok=True, status_code=200, json=lambda: body)


@pytest.fixture
def blocked(pipeline, monkeypatch, tmp_path):  # noqa: F811
    fake = BlockedScholarly()
    pipeline.fake = fake
    monkeypatch.setattr(scholar_fetcher, "scholarly", fake)
    pages = []
    monkeypatch.setattr(Navigator(), "_get_page", lambda url: pages.append(url) or CHECK_PAGE)
    pipeline.pages = pages
    pipeline.doi_org = FakeDoiOrg(monkeypatch)
    pipeline.crossref = FakeCrossref(monkeypatch, tmp_path)
    pipeline.crossref.works = [work(key) for key in "ABC"]
    return pipeline


def publication_requests(pipeline):  # noqa: F811
    return [key for key in pipeline.fake.calls if key in TITLES]


def test_check_page_is_recognised_and_not_retried(monkeypatch):
    requests_made, sleeps = [], []
    monkeypatch.setattr(
        Navigator(), "_get_page", lambda url: requests_made.append(url) or CHECK_PAGE
    )
    monkeypatch.setattr("time.sleep", sleeps.append)

    with pytest.raises(ScholarBlockedError):
        scholar_fetcher.fill_publication(entry("A"))
    with pytest.raises(ScholarBlockedError):
        scholar_fetcher.fetch_profile(SCHOLAR_ID)

    assert len(requests_made) == 2 and sleeps == []
    assert "_get_soup" not in vars(Navigator())  # scholarly is left as it was


def test_unrecognised_page_is_still_a_parsing_failure(monkeypatch):
    monkeypatch.setattr(Navigator(), "_get_page", lambda url: "<html><title>New</title></html>")
    with detect_block_pages(), pytest.raises(AttributeError):
        scholarly.fill(entry("A"))


def test_check_page_for_mandates_keeps_the_parsed_details(monkeypatch):
    details = (
        '<div id="gsc_oci_title">Title</div><div class="gs_scl">'
        '<div class="gsc_oci_field">Journal</div><div class="gsc_oci_value">J</div></div>'
    )
    monkeypatch.setattr(
        Navigator(), "_get_page", lambda url: CHECK_PAGE if "mandate" in url else details
    )
    filled = scholar_fetcher.fill_publication(entry("A") | {"public_access": True})
    assert filled["bib"]["journal"] == "J"


def test_stops_requesting_pages_after_three_blocks(blocked, caplog):
    blocked.fake.rows = [entry(key) for key in TITLES]
    caplog.set_level(logging.INFO)

    assert blocked.run() == 0

    assert publication_requests(blocked) == ["A", "B", "C"]
    assert len(blocked.pages) == 3
    stopped = [r for r in caplog.records if "not requesting any more" in r.getMessage()]
    assert len(stopped) == 1
    assert "co1" in blocked.fake.calls and "co2" in blocked.fake.calls  # profiles still work
    assert len(blocked.load()["publications"]) == 5


def test_blocked_coauthor_pages_stop_after_three_and_do_not_fail_the_run(blocked):
    blocked.fake.coauthors = [f"co{i}" for i in range(6)]
    blocked.fake.blocked_coauthors = True

    assert blocked.run() == 0

    assert [c for c in blocked.fake.calls if c.startswith("co")] == ["co0", "co1", "co2"]
    assert [c["scholar_id"] for c in blocked.load()["coauthors"]] == blocked.fake.coauthors


def test_first_run_fully_blocked_publishes_crossref_details_and_reuses_them(blocked):
    blocked.crossref.works = [work("A"), work("B")]  # C is not in Crossref

    assert blocked.run() == 0

    record = blocked.pubs()["A"]
    assert record["bib"] == {
        "title": TITLES["A"],
        "citation": "Journal J 1 (2), 3-9, 2014",
        "pub_year": 2014,
        "author": "Jodie L. Rummer and C. S. Other",
        "authors_standardised": "Rummer, J. L., Other, C. S.",
        "journal": "Journal J",
        "volume": "1",
        "number": "2",
        "pages": "3-9",
        "publisher": "Wiley",
        "abstract": "Warm & acidic.",
        "impact_factor": "5",
    }
    assert record["doi"] == "10.1234/a"
    assert record["doi_link"] == "https://doi.org/10.1234/a"
    assert record["pub_url"] == "https://publisher.test/A"
    assert record["details_source"] == "crossref" and record["filled"] is False
    unmatched = blocked.pubs()["C"]
    assert "author" not in unmatched["bib"] and "journal" not in unmatched["bib"]
    assert unmatched["doi"] == ""
    assert blocked.load()["last_fetched"]
    assert not blocked.checkpoint.exists()
    first = blocked.load()

    blocked.crossref.searches.clear()
    assert blocked.run() == 0

    assert blocked.crossref.searches == []  # details reused, the miss remembered
    assert blocked.doi_org.searches == []  # no Google searches at all
    assert blocked.load()["publications"] == first["publications"]


def test_a_miss_is_searched_again_after_a_month(blocked, monkeypatch):
    blocked.crossref.works = []
    assert blocked.run() == 0
    later = datetime.now() + timedelta(days=31)
    monkeypatch.setattr(
        cr, "datetime", SimpleNamespace(now=lambda: later, fromisoformat=datetime.fromisoformat)
    )
    blocked.crossref.searches.clear()

    assert blocked.run() == 0
    assert len(blocked.crossref.searches) == 3


def test_page_replaces_crossref_details_once_the_block_lifts(blocked):
    assert blocked.run() == 0
    blocked.fake.blocked = False

    assert blocked.run() == 0

    record = blocked.pubs()["A"]
    assert record["filled"] is True and "details_source" not in record
    assert record["doi"] == "10.1234/a"


def test_crossref_down_on_a_first_run_publishes_nothing(blocked):
    blocked.crossref.down = True
    assert blocked.run() == 1
    assert not blocked.path.exists()


def stored_record(key, **fields):
    record = entry(key)
    record.pop("container_type")
    record["filled"] = True
    record["bib"] |= {
        "author": "Jodie L Rummer",
        "journal": "Stored Journal",
        "abstract": "Stored abstract",
        "pages": "1-2",
    }
    return record | {"doi": f"10.9999/{key.lower()}", "pub_url": "https://stored.test"} | fields


def test_stored_records_keep_their_details_and_get_new_citation_counts(blocked):
    blocked.write({"publications": [stored_record(key) for key in "ABC"]})
    blocked.fake.rows = [entry("A", 100), entry("B", 50), entry("C", 10)]
    blocked.crossref.down = True  # nothing is needed from it

    assert blocked.run() == 0

    record = blocked.pubs()["A"]
    assert record["num_citations"] == 100
    assert record["bib"]["journal"] == "Stored Journal"
    assert record["bib"]["abstract"] == "Stored abstract"
    assert record["doi"] == "10.9999/a" and record["filled"] is True
    assert blocked.crossref.searches == []


def test_crossref_only_fills_what_a_stored_record_lacks(blocked):
    record = stored_record("A", doi="")
    record["bib"]["journal"] = "Journal J"
    blocked.write({"publications": [record]})
    blocked.fake.rows = [entry("A")]

    assert blocked.run() == 0

    published = blocked.pubs()["A"]
    assert published["doi"] == "10.1234/a"
    assert published["pub_url"] == "https://stored.test"
    assert published["bib"]["pages"] == "1-2"
    assert published["bib"]["abstract"] == "Stored abstract"
    assert published["bib"]["author"] == "Jodie L Rummer"
    assert published["bib"]["volume"] == "1"


def test_crossref_down_for_new_publications_is_not_a_completed_run(blocked):
    """Even when they are a small share of all publications."""
    stored = [stored_record("A"), stored_record("B"), stored_record("C")]
    for number in range(10):
        stored.append(stored_record("A", author_pub_id=f"old{number}"))
    blocked.write({"publications": stored, "last_fetched": "2020-01-01T00:00:00"})
    blocked.fake.rows = [entry("A"), entry("B"), entry("C"), entry("D", 7), entry("E")]
    blocked.fake.rows += [entry("A") | {"author_pub_id": f"old{n}"} for n in range(10)]
    blocked.crossref.down = True

    assert blocked.run() == 1

    data = blocked.load()
    assert data["last_fetched"] == "2020-01-01T00:00:00"
    assert blocked.pubs()["D"]["num_citations"] == 7
    assert blocked.pubs()["A"]["bib"]["abstract"] == "Stored abstract"
    assert blocked.checkpoint.exists()

    blocked.crossref.down = False
    blocked.crossref.works = [work("D")]
    assert blocked.run() == 0
    assert blocked.pubs()["D"]["doi"] == "10.1234/d"


def test_stops_asking_crossref_when_it_keeps_failing(blocked):
    blocked.fake.rows = [entry("A") | {"author_pub_id": f"P{n}"} for n in range(20)]
    blocked.crossref.down = True
    assert blocked.run() == 1
    assert len(blocked.crossref.searches) == crossref_details.MAX_CONSECUTIVE_FAILURES


def only_a(blocked, row=None, *works):
    blocked.fake.rows = [row or entry("A")]
    blocked.crossref.works = list(works)
    assert blocked.run() == 0
    return blocked.pubs()["A"]


@pytest.mark.parametrize(
    "candidate",
    [
        pytest.param(work("B"), id="same author, different paper"),
        pytest.param(work("A", family="Rummerfield"), id="family name only contains ours"),
        pytest.param(work("A", given="Karl"), id="another Rummer"),
        pytest.param(work("A", year=2019), id="another year"),
        pytest.param(work("A", **{"container-title": ["Other Journal"]}), id="another journal"),
        pytest.param(work("A", volume="44"), id="another volume"),
        pytest.param(work("A", type="component"), id="not a publication"),
        pytest.param(work("A", type="posted-content"), id="preprint of a journal article"),
    ],
)
def test_doubtful_match_is_rejected(blocked, candidate):
    record = only_a(blocked, None, candidate)
    assert record["doi"] == ""
    assert "author" not in record["bib"]


def test_two_equally_good_works_are_ambiguous(blocked):
    record = only_a(blocked, None, work("A"), work("A", doi="10.1234/a2"))
    assert record["doi"] == ""


def preprint(**fields):
    return work(
        "A",
        doi="10.1101/pre",
        type="posted-content",
        institution=[{"name": "bioRxiv"}],
        **{"container-title": [], "volume": "", **fields},
    )


@pytest.mark.parametrize(
    ("citation", "doi", "journal"),
    [
        ("Journal J 1 (2), 3-9, 2014", "10.1234/a", "Journal J"),
        ("bioRxiv, 2014.01.01.000001, 2014", "10.1101/pre", "bioRxiv"),
    ],
)
def test_preprint_or_published_version_follows_the_listing(blocked, citation, doi, journal):
    record = only_a(blocked, entry("A", citation=citation), preprint(), work("A"))
    assert record["doi"] == doi
    assert record["bib"]["journal"] == journal


def test_published_online_a_year_earlier_still_matches(blocked):
    candidate = work("A", year=2013, **{"published-print": {"date-parts": [[2014]]}})
    assert only_a(blocked, None, candidate)["bib"]["pub_year"] == 2014


def test_conference_listing_is_not_searched(blocked):
    row = entry("A", citation="Annual Meeting of the Society, 2014")
    record = only_a(blocked, row, work("A"))
    assert record["doi"] == ""
    assert blocked.crossref.searches == []


def test_match_fields_are_cleaned_for_the_served_formats(blocked):
    candidate = work(
        "A",
        page="cot023-cot023",
        author=[{"given": "J.L.", "family": "Rummer"}, {"name": "Reef and Ocean Group"}],
        **{"container-title": ["Ecology &amp; Evolution"]},
    )
    row = entry("A", citation="Ecology & Evolution 1 (2), cot023, 2014")
    bib = only_a(blocked, row, candidate)["bib"]
    assert bib["journal"] == "Ecology & Evolution"
    assert bib["pages"] == "cot023"
    assert bib["author"] == "J. L. Rummer and Reef & Ocean Group"


def test_blocked_coauthor_keeps_the_stored_record_unchanged(blocked):
    stored = [{"scholar_id": c, "name": c, "hindex": 3} for c in ("co1", "co2")]
    blocked.write({"publications": [stored_record("A")], "coauthors": stored})
    blocked.fake.blocked_coauthors = True

    assert blocked.run() == 0

    assert blocked.load()["coauthors"] == stored


def test_work_with_an_unexpected_shape_does_not_crash_the_run(blocked):
    blocked.crossref.works = [work("A", resource="not an object"), work("B"), work("C")]

    assert blocked.run() == 0

    assert blocked.pubs()["A"]["num_citations"] == 10
    assert blocked.pubs()["B"]["doi"] == "10.1234/b"


def test_doi_search_ignores_a_malformed_item(blocked):
    blocked.crossref.works = [work("A", author=None)]
    assert cr.search_doi_by_title(TITLES["A"], "Rummer") is None


def profile_page(*keys, more=False):
    rows = "".join(
        f'<tr class="gsc_a_tr"><td><a class="gsc_a_at" href="/citations?citation_for_view='
        f'{SCHOLAR_ID}:{key}">Paper {key}</a></td><td class="gsc_a_h">2014</td></tr>'
        for key in keys
    )
    disabled = "" if more else "disabled"
    return (
        f'<html><link rel="canonical" href="https://x/citations?user={SCHOLAR_ID}">'
        f'<div id="gsc_prf_in">Jodie L Rummer</div><table>{rows}</table>'
        f'<button id="gsc_bpf_more" {disabled}></button></html>'
    )


def fill_profile(monkeypatch, page_for):
    monkeypatch.setattr(Navigator(), "_get_page", page_for)
    author = {
        "container_type": "Author",
        "scholar_id": SCHOLAR_ID,
        "source": "AUTHOR_PROFILE_PAGE",
        "filled": [],
    }
    with detect_block_pages():
        return scholarly.fill(author, sections=["publications", "public_access"])


def test_blocked_mandates_list_does_not_lose_the_profile(monkeypatch):
    author = fill_profile(
        monkeypatch, lambda url: CHECK_PAGE if "list_mandates" in url else profile_page("A", "B")
    )
    assert [p["bib"]["title"] for p in author["publications"]] == ["Paper A", "Paper B"]


@pytest.mark.parametrize("blocked_url", ["pagesize", "cstart"])
def test_blocked_profile_listing_page_is_a_block(monkeypatch, blocked_url):
    with pytest.raises(ScholarBlockedError):
        fill_profile(
            monkeypatch,
            lambda url: CHECK_PAGE if blocked_url in url else profile_page("A", more=True),
        )


def preprint_then_published(blocked):
    blocked.fake.rows = [entry("A", citation="bioRxiv, 2014.01.01.000001, 2014")]
    blocked.crossref.works = [preprint()]
    assert blocked.run() == 0
    first = blocked.pubs()["A"]
    assert first["doi"] == "10.1101/pre"
    blocked.fake.rows = [entry("A", 9, year="2015", citation="Journal J 1 (2), 3-9, 2015")]
    blocked.crossref.works = [preprint(), work("A", year=2015)]
    return first


def test_new_version_in_the_listing_replaces_the_crossref_details(blocked):
    preprint_then_published(blocked)

    assert blocked.run() == 0

    record = blocked.pubs()["A"]
    assert record["doi"] == "10.1234/a"
    assert record["doi_link"] == "https://doi.org/10.1234/a"
    assert record["pub_url"] == "https://publisher.test/A"
    assert record["bib"]["journal"] == "Journal J"
    assert record["bib"]["pub_year"] == 2015
    assert record["bib"]["citation"] == "Journal J 1 (2), 3-9, 2015"


@pytest.mark.parametrize("outcome", ["unmatched", "crossref down"])
def test_versions_are_never_mixed(blocked, outcome):
    first = preprint_then_published(blocked)
    blocked.crossref.works = []
    blocked.crossref.down = outcome == "crossref down"

    assert blocked.run() == 0

    assert blocked.pubs()["A"] == first | {"num_citations": 9}


def test_listing_only_record_follows_the_listing(blocked):
    blocked.crossref.works = []
    blocked.fake.rows = [entry("A", year="2014")]
    assert blocked.run() == 0
    blocked.fake.rows = [entry("A", year="2015", citation="New venue, 2015")]

    assert blocked.run() == 0

    bib = blocked.pubs()["A"]["bib"]
    assert (bib["pub_year"], bib["citation"]) == ("2015", "New venue, 2015")


@pytest.mark.parametrize(
    ("citation", "fields"),
    [
        pytest.param("Null, 2014", {}, id="Scholar's placeholder venue"),
        pytest.param(
            "Elsevier, 2014",
            {"type": "book-chapter", "publisher": "Elsevier BV"},
            id="publisher listed for a chapter",
        ),
    ],
)
def test_listing_venue_that_names_no_journal(blocked, citation, fields):
    candidate = work("A", **fields)
    assert only_a(blocked, entry("A", citation=citation), candidate)["doi"] == "10.1234/a"


@pytest.mark.parametrize("doi", ["10.9999/a", ""])
def test_stored_record_gets_its_author_names_standardised_again(blocked, doi):
    record = stored_record("A", doi=doi)
    record["bib"] |= {"author": "Jodie L Rummer", "authors_standardised": "Wrong, W."}
    blocked.write({"publications": [record]})
    blocked.fake.rows = [entry("A")]
    blocked.crossref.works = []

    assert blocked.run() == 0

    assert blocked.pubs()["A"]["bib"]["authors_standardised"] == "Rummer, J. L."


DUTCH_AUTHORS = [
    {"given": "Jodie L.", "family": "Rummer"},
    {"given": "Ingrid E.", "family": "Van Putten"},
    {"given": "Vera", "family": "Te Velde"},
    {"name": "Reef Group"},
]
DUTCH_NAMES = "Rummer, J. L., Van Putten, I. E., Te Velde, V., Reef Group"


def test_crossref_family_names_are_not_split_again_by_later_runs(blocked):
    blocked.crossref.works = [work("A", author=DUTCH_AUTHORS)]
    blocked.fake.rows = [entry("A")]

    for _run in range(2):
        assert blocked.run() == 0
        bib = blocked.pubs()["A"]["bib"]
        assert bib["authors_standardised"] == DUTCH_NAMES
        assert bib["author"] == (
            "Jodie L. Rummer and Ingrid E. Van Putten and Vera Te Velde and Reef Group"
        )


def published_with_split_names(blocked):
    """A record as published before names were built from Crossref's parts."""
    blocked.crossref.works = [work("A", author=DUTCH_AUTHORS)]
    blocked.fake.rows = [entry("A")]
    assert blocked.run() == 0
    data = blocked.load()
    record = data["publications"][0]
    del record["authors_source"]
    record["bib"]["authors_standardised"] = "Rummer, J. L., Putten, I. E. V."
    blocked.write(data)


def test_names_already_published_wrongly_are_corrected(blocked):
    published_with_split_names(blocked)
    blocked.crossref.down = True
    assert blocked.run() == 0  # nothing is lost, and it is tried again
    assert "authors_source" not in blocked.pubs()["A"]

    blocked.crossref.down = False
    assert blocked.run() == 0
    assert blocked.pubs()["A"]["bib"]["authors_standardised"] == DUTCH_NAMES

    blocked.crossref.searches.clear()
    assert blocked.run() == 0
    assert blocked.crossref.searches == []
    assert blocked.pubs()["A"]["bib"]["authors_standardised"] == DUTCH_NAMES


def test_names_are_not_taken_from_a_work_with_other_authors(blocked):
    published_with_split_names(blocked)
    blocked.crossref.works = [work("A", author=DUTCH_AUTHORS[:2])]

    assert blocked.run() == 0

    assert "authors_source" not in blocked.pubs()["A"]
