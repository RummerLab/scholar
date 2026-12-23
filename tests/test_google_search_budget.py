"""The Google title-search fallback is rationed, and misses are remembered."""

import pytest

from src import crossref as cr
from src import doi, google_search_budget


@pytest.fixture
def searches(monkeypatch):
    """Crossref finds nothing and Google returns one page without a DOI."""
    made = []
    monkeypatch.setattr(doi.time, "sleep", lambda seconds: None)
    monkeypatch.setattr(cr, "search_doi_by_title", lambda *a: None)
    monkeypatch.setattr(doi, "search", lambda title: made.append(title) or iter(["https://p.test"]))
    monkeypatch.setattr(doi, "get_doi", lambda url, author: None)
    return made


def test_searches_per_run_are_limited(searches):
    for number in range(google_search_budget.MAX_PER_RUN + 5):
        doi.get_doi_from_title(f"Title {number}", "Rummer")
    assert len(searches) == google_search_budget.MAX_PER_RUN


def test_a_miss_is_remembered_by_later_runs(searches):
    doi.get_doi_from_title("Title", "Rummer")
    google_search_budget.reset()  # a new run
    doi.get_doi_from_title("Title", "Rummer")
    assert searches == ["Title"]


@pytest.mark.parametrize("failure", [OSError("429"), None])
def test_an_error_or_no_results_ends_searching_without_recording_a_miss(
    searches, monkeypatch, failure
):
    """googlesearch returns nothing at all when Google blocks it."""

    def search(title):
        searches.append(title)
        if failure:
            raise failure
        return iter([])

    monkeypatch.setattr(doi, "search", search)
    doi.get_doi_from_title("First", "Rummer")
    doi.get_doi_from_title("Second", "Rummer")
    google_search_budget.reset()
    doi.get_doi_from_title("First", "Rummer")
    assert searches == ["First", "First"]


@pytest.mark.parametrize("problem", ["bad result", "crossref unavailable"])
def test_a_search_with_an_unchecked_result_is_not_a_miss(searches, monkeypatch, problem):
    def get_doi(url, author):
        if problem == "bad result":
            raise ValueError("bad page")
        return "10.1000/x"

    def unavailable(doi):
        raise cr.CrossrefUnavailableError("503")

    monkeypatch.setattr(doi, "get_doi", get_doi)
    monkeypatch.setattr(cr, "get_crossref_works_response", unavailable)
    doi.get_doi_from_title("Title", "Rummer")
    google_search_budget.reset()
    doi.get_doi_from_title("Title", "Rummer")
    assert searches == ["Title", "Title"]
