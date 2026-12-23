"""A citation count may only be read from the result that matches the article (issue 152)."""

from types import SimpleNamespace

import pytest

from src import scholar_citations as sc

DOI = "10.1000/example"
TITLE = "Thermal tolerance of coral reef fishes under ocean warming"
NO_MATCH = "<div>Your search - <b>x</b> - did not match any articles.</div>"
BLOCKED = "<p>Our systems have detected unusual traffic from your network</p>"


def _result(title: str, cited: int | None = None) -> str:
    link = f'<div class="gs_fl"><a href="/c">Cited by {cited}</a></div>' if cited else ""
    return (
        '<div class="gs_r gs_or"><div class="gs_ri">'
        f'<h3 class="gs_rt"><a href="/a">{title}</a></h3>{link}</div></div>'
    )


@pytest.fixture(autouse=True)
def isolated(monkeypatch, tmp_path):
    monkeypatch.setattr(sc, "CACHE_DIR", str(tmp_path))
    monkeypatch.setattr(sc, "get_request_proxy_chain", lambda: [None])
    monkeypatch.setattr(sc, "get_request_proxy_chain_summary", lambda: "direct")
    _crossref(monkeypatch, TITLE)


def _crossref(monkeypatch, title):
    metadata = SimpleNamespace(authors=["Jodie Rummer"], author_families=["Rummer"], title=title)
    monkeypatch.setattr(sc, "get_crossref_metadata_cached", lambda *_a, **_k: metadata)


def _pages(monkeypatch, *pages):
    """Serve the pages in order; a call beyond them fails the test."""
    queue = list(pages)

    def get(url, **_kwargs):
        return SimpleNamespace(ok=True, status_code=200, url=url, text=queue.pop(0))

    monkeypatch.setattr(sc._scholar_session, "get", get)
    return queue


def _seed(citations=57):
    sc._write_cache(
        DOI,
        "scholar",
        {"found": True, "citations": citations, "last_fetched_result": "success"},
    )
    return sc._read_cache(DOI, "scholar")[0]["last_successful_fetch"]


def _fetch():
    return sc.fetch_google_scholar_citations(DOI, force_refresh=True)


@pytest.mark.parametrize(
    "pages",
    [
        [BLOCKED],
        [NO_MATCH, BLOCKED],
        ["<h1>Before you continue</h1> We use cookies"],
        ["<html>Service page with a Cited by 3 mention</html>"],
        [NO_MATCH, "<html>Service page</html>"],
    ],
    ids=["doi-blocked", "title-blocked", "consent", "unknown", "title-unknown"],
)
def test_unreadable_pages_keep_the_previous_count(monkeypatch, pages):
    previous = _seed()
    _pages(monkeypatch, *pages)

    result = _fetch()

    assert result.citations == 57
    assert result.last_fetched_result == sc.FETCH_RESULT_BLOCKED
    assert result.last_successful_fetch == previous
    assert "blocked requests on all proxies" in result.warning
    entry = sc._read_cache(DOI, "scholar")[0]
    assert (entry["citations"], entry["last_successful_fetch"]) == (57, previous)


@pytest.mark.parametrize(
    "page",
    [
        _result(TITLE) + _result("Another paper entirely", 900),
        _result("Another paper entirely", 900) + _result(TITLE),
    ],
)
def test_matching_result_without_cited_by_is_zero(monkeypatch, page):
    _pages(monkeypatch, page)

    result = _fetch()

    assert (result.citations, result.last_fetched_result) == (0, sc.FETCH_RESULT_SUCCESS)


@pytest.mark.parametrize(
    ("crossref_title", "scholar_title"),
    [
        (TITLE, TITLE.upper() + "."),
        (TITLE, f"<span>[PDF]</span><span>[PDF]</span> {TITLE}"),
        (TITLE, f"<span>[HTML]</span> {TITLE}"),
        (TITLE, "<span>[CITATION]</span><span>[C]</span> " + TITLE),
        (TITLE, "Thermal tolerance of coral reef fishes under …"),
        (TITLE, TITLE + ": a global synthesis"),
        (TITLE + ": a global synthesis", TITLE),
        (
            "Effects of CO<sub>2</sub> on <i>Acanthochromis</i> &amp; kin",
            "Effects of CO2 on Acanthochromis &amp; kin",
        ),
        ("Physiology of the sharks’ gill – a review", "Physiology of the sharks' gill-a review"),
    ],
)
def test_good_title_variants_match(monkeypatch, crossref_title, scholar_title):
    _crossref(monkeypatch, crossref_title)
    _pages(monkeypatch, _result("Another paper entirely", 900) + _result(scholar_title, 12))

    assert _fetch().citations == 12


@pytest.mark.parametrize(
    "other",
    [
        "Thermal tolerance of coral reef fishes under ocean acidification",
        "Thermal tolerance",
        "Thermal …",
    ],
)
def test_other_titles_do_not_match(monkeypatch, other):
    previous = _seed()
    _pages(monkeypatch, _result(other, 900), _result(other, 900))

    result = _fetch()

    assert result.citations == 57
    assert result.last_fetched_result == sc.FETCH_RESULT_NOT_FOUND
    assert result.last_successful_fetch == previous
    assert result.warning is None


def test_part_numbers_are_not_confused(monkeypatch):
    _crossref(monkeypatch, "Swimming performance of sharks. Part I")
    page = _result("Swimming performance of sharks. Part II", 900)
    _pages(monkeypatch, page, page)

    assert _fetch().citations is None


def test_unmatched_doi_hit_falls_back_to_title_search(monkeypatch):
    queue = _pages(monkeypatch, _result("A paper citing the DOI", 900), _result(TITLE, 8))

    assert _fetch().citations == 8
    assert not queue


@pytest.mark.parametrize("previous", [57, None])
def test_article_in_neither_search(monkeypatch, previous):
    if previous:
        _seed(previous)
    _pages(monkeypatch, NO_MATCH, NO_MATCH)

    result = _fetch()

    assert (result.found, result.citations) == (True, previous)
    assert result.last_fetched_result == sc.FETCH_RESULT_NOT_FOUND
    assert result.warning is None
    assert sc.list_cached_dois_with_warning() == set()


def test_sole_result_is_accepted_without_a_crossref_title(monkeypatch):
    _crossref(monkeypatch, None)
    _pages(monkeypatch, _result("Whatever Scholar calls it", 4))

    assert _fetch().citations == 4


def test_several_results_without_a_crossref_title_are_not_guessed(monkeypatch):
    _crossref(monkeypatch, None)
    _pages(monkeypatch, _result("One", 4) + _result("Two", 5))

    assert _fetch().citations is None


def test_result_page_with_captcha_scripts_is_not_a_block(monkeypatch):
    _pages(monkeypatch, "<script>var recaptcha;</script>" + _result(TITLE))

    result = _fetch()

    assert (result.citations, result.last_fetched_result) == (0, sc.FETCH_RESULT_SUCCESS)


@pytest.mark.parametrize(
    ("url", "citations"),
    [
        ("https://scholar.google.com/scholar?q=x", 3),
        ("https://scholar.google.com.au/scholar?q=x", 3),
        ("https://scholar.google.co.uk/scholar?q=x", 3),
        ("https://scholar.google.de/scholar?q=x", 3),
        ("https://consent.google.com/ml?continue=https://scholar.google.com/scholar", 57),
        ("https://www.google.com/sorry/index?continue=https://scholar.google.com/scholar", 57),
        ("https://scholar.google.com.evil.test/scholar", 57),
        ("https://evil.test/scholar.google.com", 57),
        ("https://notscholar.google.com/scholar", 57),
    ],
)
def test_only_pages_served_by_scholar_are_read(monkeypatch, url, citations):
    _seed()
    page = SimpleNamespace(ok=True, status_code=200, url=url, text=_result(TITLE, 3))
    monkeypatch.setattr(sc._scholar_session, "get", lambda *_a, **_k: page)

    assert _fetch().citations == citations


@pytest.mark.parametrize(
    "page",
    [
        # Two different papers extend the Crossref title, so neither is trusted
        _result(f"{TITLE}: part one", 900) + _result(f"{TITLE}: part two", 901),
        _result(f"{TITLE}? A reply", 900),
    ],
)
def test_uncertain_partial_matches_are_not_read(monkeypatch, page):
    _pages(monkeypatch, page, page)

    assert _fetch().citations is None


def test_ellipsis_in_the_crossref_title_is_not_a_cut(monkeypatch):
    _crossref(monkeypatch, "Into the deep and far beyond the reef\u2026")
    page = _result("Into the deep and far beyond the reef edge", 900)
    _pages(monkeypatch, page, page)

    assert _fetch().citations is None
