"""Title checks on title-based DOI matches, and the resolver's fallbacks."""

import json
from types import SimpleNamespace

import pytest

from src import crossref as cr
from src import doi
from src import doi_resolver as resolver
from src.doi_utils import titles_match

TITLE = "Coral reef fishes in a warming ocean: a global assessment"
MAIN = "Coral reef fishes in a warming ocean"
OTHER = "Sharks under ocean acidification"


@pytest.mark.parametrize(
    ("first", "second"),
    [
        (TITLE, TITLE.upper() + "."),
        ("CO2 effects on coral-reef fish", "CO<sub>2</sub> effects on coral\u2010reef fish"),
        ("Effects of CO2 & heat", "Effects of CO\u2082 &amp;amp; heat"),
        ("Physiology of Amphiprion melanopus", "Physiology of <i>Amphiprion melanopus</i>"),
        ("Coral reef fishes in a warming oc\u2026", TITLE),
        ("Coral reef fishes in a warming ...", TITLE),
        (MAIN, TITLE),
        (TITLE, MAIN),
        ("Ecolog\u00eda de tiburones", "Ecologia de tiburones"),
    ],
)
def test_titles_match(first, second):
    assert titles_match(first, second)


@pytest.mark.parametrize(
    ("first", "second"),
    [
        (TITLE, OTHER),
        ("Coral reef fishes", MAIN),
        ("Sharks in warm seas", "Sharks in warm seas: a review"),
        ("Thermalthresholdsofjuveniles", "Thermalthresholdsofjuveniles: a review"),
        (MAIN, f"{MAIN}? A reply"),
        (f"{MAIN}: part one", f"{MAIN}: part one: a reply"),
        (MAIN + " and beyond: notes", "Coral reef fishes in a warming ocean an\u2026 and more"),
        (MAIN, f"{MAIN}: a glob\u2026"),
        ("[...]", "[---]"),
        (MAIN, f"Correction: {MAIN}"),
        (f"{MAIN}: part 1", f"{MAIN}: part 2"),
        ("Sharks: a review", "Sharks: a reply"),
        ("Sharks", "Sharks: a review"),
        ("Coral\u2026", TITLE),
        ("", ""),
        ("...", TITLE),
        (TITLE, None),
    ],
)
def test_titles_do_not_match(first, second):
    assert not titles_match(first, second)


@pytest.fixture(autouse=True)
def _isolated(monkeypatch, tmp_path):
    monkeypatch.setattr(cr, "_CACHE_ROOT", str(tmp_path))
    monkeypatch.setattr(cr, "_crossref_title_cache", None)
    monkeypatch.setattr(cr, "_logged_failures", set())
    monkeypatch.setattr(doi, "last_scraped", {})
    monkeypatch.setattr(doi.time, "sleep", lambda s: None)


def _work(value, title, subtitle=None):
    work = {"DOI": value, "title": [title], "author": [{"family": "Rummer"}]}
    if subtitle:
        work["subtitle"] = [subtitle]
    return work


def _crossref(monkeypatch, *items):
    body = json.dumps({"status": "ok", "message": {"items": list(items)}})
    reply = SimpleNamespace(ok=True, status_code=200, json=lambda: json.loads(body))
    monkeypatch.setattr(cr._crossref_session, "get", lambda *a, **k: reply)


@pytest.mark.parametrize(
    ("items", "expected"),
    [
        ([_work("10.1/other", OTHER)], None),
        ([_work("10.1/other", OTHER), _work("10.1/right", TITLE)], "10.1/right"),
        ([_work("10.1/main", MAIN), _work("10.1/right", TITLE)], "10.1/right"),
        ([_work("10.1/split", MAIN, "a global assessment")], "10.1/split"),
        ([_work("10.1/main", MAIN)], "10.1/main"),
        (
            [_work("10.1/a", f"{TITLE}: part one"), _work("10.1/b", f"{TITLE}: part two")],
            None,
        ),
    ],
)
def test_crossref_search_checks_the_title(monkeypatch, items, expected):
    _crossref(monkeypatch, *items)

    assert cr.search_doi_by_title(TITLE, "Rummer") == expected


def test_cached_matches_from_before_the_title_check_are_searched_again(monkeypatch):
    cache_file = cr._title_cache_file()
    cache_file.parent.mkdir(parents=True)
    old = {
        "_version": 2,
        cr._cache_key(TITLE, "Rummer"): "10.1/unchecked",
        cr._cache_key(OTHER, "Rummer"): None,
    }
    cache_file.write_text(json.dumps(old), encoding="utf-8")
    _crossref(monkeypatch, _work("10.1/right", TITLE))

    assert cr.search_doi_by_title(TITLE, "Rummer") == "10.1/right"
    assert cr.search_doi_by_title(OTHER, "Rummer") is None


@pytest.fixture
def google(monkeypatch):
    """Crossref title search finds nothing; Google returns two result pages."""
    state = {"works": {}, "pages": {}}
    monkeypatch.setattr(cr, "search_doi_by_title", lambda *a: None)
    urls = [f"https://p.test/doi/10.1000/{n}" for n in ("first", "second")]
    monkeypatch.setattr(doi, "search", lambda title: iter(urls))
    monkeypatch.setattr(doi, "get_url_content", lambda url: state["pages"].get(url))

    def works(value, force_refresh=False):
        reply = state["works"].get(value)
        if isinstance(reply, Exception):
            raise reply
        return {"status": "ok", "message": reply} if reply else None

    monkeypatch.setattr(cr, "get_crossref_works_response", works)
    state["urls"] = urls
    return state


def test_google_result_with_the_wrong_title_is_skipped(google):
    google["works"] = {
        "10.1000/first": _work("10.1000/first", OTHER),
        "10.1000/second": _work("10.1000/second", TITLE),
    }

    assert doi.get_doi_from_title(TITLE, "Rummer") == "10.1000/second"


def test_crossref_title_outranks_the_page_title(google):
    google["works"] = {"10.1000/first": _work("10.1000/first", OTHER)}
    google["pages"] = {google["urls"][0]: f"<title>{TITLE}</title>"}

    assert doi.get_doi_from_title(TITLE, "Rummer") is None


def test_unavailable_crossref_is_not_accepted(google):
    google["works"] = {"10.1000/first": cr.CrossrefUnavailableError("503")}
    google["pages"] = {google["urls"][0]: f"<title>{TITLE}</title>"}

    assert doi.get_doi_from_title(TITLE, "Rummer") is None


@pytest.mark.parametrize(
    "html",
    [
        f'<meta name="citation_title" content="{TITLE}">',
        f'<meta property="og:title" content="{TITLE}">',
        f"<title>{TITLE} | Some Journal</title>",
    ],
)
def test_doi_unknown_to_crossref_is_checked_against_the_page(google, html):
    google["pages"] = {google["urls"][0]: html}

    assert doi.get_doi_from_title(TITLE, "Rummer") == "10.1000/first"


def test_failing_google_search_returns_nothing(google, monkeypatch):
    def search(title):
        raise OSError("429")
        yield

    monkeypatch.setattr(doi, "search", search)

    assert doi.get_doi_from_title(TITLE, "Rummer") is None


def test_one_bad_google_result_does_not_end_the_search(google, monkeypatch):
    google["works"] = {"10.1000/second": _work("10.1000/second", TITLE)}
    real = doi.get_doi

    def get_doi(url, author):
        if url == google["urls"][0]:
            raise ValueError("bad page")
        return real(url, author)

    monkeypatch.setattr(doi, "get_doi", get_doi)

    assert doi.get_doi_from_title(TITLE, "Rummer") == "10.1000/second"


@pytest.fixture
def lookups(monkeypatch):
    """Record the resolver's lookups; no handle or short DOI service is contacted."""
    state = {"url": None, "title": "10.1000/TITLE", "calls": [], "registered": set()}

    def by_url(url, author):
        state["calls"].append("url")
        if isinstance(state["url"], Exception):
            raise state["url"]
        return state["url"]

    def by_title(title, author):
        state["calls"].append("title")
        return state["title"]

    def resolved(value):
        return f"https://pub.test/{value}" if value in state["registered"] else None

    monkeypatch.setattr(resolver, "_get_doi_impl", by_url)
    monkeypatch.setattr(resolver, "_get_doi_from_title_impl", by_title)
    monkeypatch.setattr(resolver, "get_doi_link", lambda d: f"https://doi.org/{d}")
    monkeypatch.setattr(resolver, "get_doi_resolved_link", resolved)
    monkeypatch.setattr(doi, "_handle_status", lambda d: d in state["registered"])
    monkeypatch.setattr(resolver, "get_doi_short", lambda d: None)
    return state


@pytest.mark.parametrize(
    ("url", "found", "calls"),
    [
        ("https://pub.test/a", None, ["url", "title"]),
        ("https://pub.test/a", ValueError("bad page"), ["url", "title"]),
        ("", None, ["title"]),
        (None, None, ["title"]),
        ("https://scholar.google.com/x", None, ["title"]),
    ],
)
def test_title_search_backs_up_the_url_lookup(lookups, url, found, calls):
    lookups["url"] = found

    result = resolver.resolve_doi_for_publication(url, "A title", "Rummer")

    assert result["doi"] == "10.1000/title"
    assert lookups["calls"] == calls


def test_short_doi_failure_keeps_the_doi(lookups, monkeypatch):
    lookups["url"] = "10.1000/found"
    monkeypatch.setattr(resolver, "get_doi_short", doi.get_doi_short)
    monkeypatch.setattr(doi, "get_doi_short_api", lambda d: {})

    result = resolver.resolve_doi_for_publication("https://pub.test/a", "T", "Rummer")

    assert result["doi"] == "10.1000/found"
    assert result["doi_short"] == ""


def test_blank_resolved_link_is_looked_up_again(lookups):
    lookups["registered"] = {"10.1000/x"}

    result = resolver.resolve_doi_for_publication(
        "", "T", "Rummer", previous_doi="10.1000/x", previous_doi_resolved_link=""
    )

    assert result["doi_resolved_link"] == "https://pub.test/10.1000/x"
    assert lookups["calls"] == []


@pytest.mark.parametrize(
    ("stored", "registered", "expected"),
    [
        ("10.1111/GCB.15127/full", {"10.1111/gcb.15127"}, "10.1111/gcb.15127"),
        ("10.1101/123456v1.full.pdf", {"10.1101/123456"}, "10.1101/123456"),
        ("10.1242/123456/6067462", {"10.1242/123456"}, "10.1242/123456"),
        # A registered DOI is never changed, and nothing is guessed in an outage
        (IOP := "10.1088/1748-9326/4/4/045101", {IOP}, IOP),
        ("10.1000/x/full", {"10.1000/x/full", "10.1000/x"}, "10.1000/x/full"),
        ("10.1111/gcb.15127/full", set(), "10.1111/gcb.15127/full"),
    ],
)
def test_stored_doi_is_corrected(lookups, stored, registered, expected):
    lookups["registered"] = registered

    result = resolver.resolve_doi_for_publication("", "T", "Rummer", previous_doi=stored)

    assert result["doi"] == expected
    assert lookups["calls"] == []


def test_correcting_a_stored_doi_replaces_its_links(lookups):
    lookups["registered"] = {"10.1000/x"}

    result = resolver.resolve_doi_for_publication(
        "",
        "T",
        "Rummer",
        previous_doi="10.1000/X/full",
        previous_doi_link="https://doi.org/10.1000/X/full",
        previous_doi_short="10/bad",
        previous_doi_short_link="https://doi.org/10/bad",
        previous_doi_resolved_link="https://wrong.test",
    )

    assert result == {
        "doi": "10.1000/x",
        "doi_link": "https://doi.org/10.1000/x",
        "doi_short": "",
        "doi_short_link": "",
        "doi_resolved_link": "https://pub.test/10.1000/x",
    }
