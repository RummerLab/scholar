"""A transient Altmetric failure must not replace cached successful data."""

import importlib
import io
import logging
from datetime import datetime, timedelta
from pathlib import Path

import pytest
import requests
import requests_cache
from urllib3 import HTTPResponse

from src import altmetric as am
from src import scholar_citations as sc
from src.crossref import CrossrefResponse

DOI = "10.1000/altmetric-outage"
OLD = {"found": True, "score": 5, "details": {"doi": DOI, "score": 5, "title": "Old"}}
PAGE = '<div class="document-header"><h1>New title</h1></div>'
CHALLENGE = "<html><title>Attention Required! | Cloudflare</title></html>"


@pytest.fixture(autouse=True)
def _cache_dir(monkeypatch, tmp_path):
    monkeypatch.setattr(sc, "CACHE_DIR", str(tmp_path))


class _Adapter(requests.adapters.BaseAdapter):
    """Serve canned responses in order; an exception in the list is raised."""

    def __init__(self, *replies):
        super().__init__()
        self.replies = list(replies)

    def send(self, request, **_kwargs):
        reply = self.replies.pop(0) if len(self.replies) > 1 else self.replies[0]
        if isinstance(reply, Exception):
            raise reply
        status, body, *location = reply
        response = requests.Response()
        response.status_code = status
        response.url = request.url
        response.request = request
        response.raw = HTTPResponse(
            body=io.BytesIO(body.encode()), status=status, preload_content=False
        )
        response.encoding = "utf-8"
        if location:
            response.headers["Location"] = location[0]
        return response

    def close(self):
        pass


def _altmetric_replies(monkeypatch, *replies) -> None:
    session = requests_cache.CachedSession(backend="memory", allowable_codes=(200, 301))
    session.mount("https://", _Adapter(*replies))
    monkeypatch.setattr(am, "_altmetric_session", session)
    monkeypatch.setattr(am, "get_request_proxy_chain", lambda: [None])


def _allowed_author(monkeypatch) -> None:
    monkeypatch.setattr(
        sc,
        "get_crossref_metadata_cached",
        lambda *_a, **_k: CrossrefResponse(
            title="Title", authors=["Jodie Rummer"], author_families=["Rummer"]
        ),
    )


def _seed(value: dict, *, prefix: str = "altmetric", expired: bool = False) -> None:
    sc._write_cache(
        DOI,
        prefix,
        {"last_fetched_result": sc.FETCH_RESULT_SUCCESS, **value},
        cache_seconds=-60 if expired else 3600,
    )


def _entry() -> dict:
    cached, _ = sc._read_cache(DOI, "altmetric")
    assert cached is not None
    return cached


def _ttl() -> timedelta:
    return datetime.fromisoformat(_entry()["expires_at"]) - datetime.now()


@pytest.mark.parametrize(
    "reply",
    [
        (403, CHALLENGE),
        (429, ""),
        (503, ""),
        (200, CHALLENGE),
        requests.Timeout("slow"),
    ],
)
def test_failed_page_fetch_raises(monkeypatch, reply):
    _altmetric_replies(monkeypatch, reply)

    with pytest.raises(am.AltmetricUnavailableError):
        am.fetch_altmetric_details(DOI)


def test_parse_error_after_the_title_raises(monkeypatch):
    _altmetric_replies(monkeypatch, (200, PAGE))

    def broken(_soup):
        raise ValueError("markup changed")

    monkeypatch.setattr(am, "_parse_score_panel", broken)

    with pytest.raises(am.AltmetricUnavailableError):
        am.fetch_altmetric_details(DOI)


@pytest.mark.parametrize("status", [404, 410])
def test_untracked_doi_returns_none(monkeypatch, status):
    _altmetric_replies(monkeypatch, (status, ""))

    assert am.fetch_altmetric_details(DOI) is None


@pytest.mark.parametrize("redirected", [False, True])
def test_unusable_page_is_not_replayed_from_the_http_cache(monkeypatch, redirected):
    first = [(200, CHALLENGE)]
    if redirected:
        first.insert(0, (301, "", "https://www.altmetric.com/details/1"))
    second = [(200, PAGE)]
    _altmetric_replies(monkeypatch, *first, *second)

    with pytest.raises(am.AltmetricUnavailableError):
        am.fetch_altmetric_details(DOI)
    assert am.fetch_altmetric_details(DOI).title == "New title"


@pytest.mark.parametrize("force_refresh", [False, True])
def test_failed_refetch_keeps_previous_score_and_details(monkeypatch, force_refresh):
    _seed(OLD, expired=not force_refresh)
    previous = _entry()["last_successful_fetch"]
    _allowed_author(monkeypatch)
    _altmetric_replies(monkeypatch, (503, ""))

    result = sc.fetch_altmetric_score(DOI, force_refresh=force_refresh)

    assert (result.found, result.score, result.details) == (True, 5, OLD["details"])
    assert result.last_successful_fetch == previous
    assert result.last_fetched_result == sc.FETCH_RESULT_ERROR
    assert (_entry()["score"], _entry()["details"]) == (5, OLD["details"])
    assert _entry()["last_successful_fetch"] == previous
    assert _entry()["warning"]
    assert DOI in sc.list_cached_dois_with_warning()


@pytest.mark.parametrize(
    "previous",
    [None, {"found": False, "score": None, "error_reason": "Author not in allowlist"}],
)
def test_failed_fetch_without_previous_data_stays_found_and_is_retried(monkeypatch, previous):
    if previous:
        _seed(previous, expired=True)
    _allowed_author(monkeypatch)
    _altmetric_replies(monkeypatch, (503, ""))

    result = sc.fetch_altmetric_score(DOI)

    assert (result.found, result.score) == (True, None)
    assert result.details == {"doi": DOI, "score": None}
    assert result.last_fetched_result == sc.FETCH_RESULT_ERROR
    assert result.error_reason is None
    assert _entry()["warning"]


def test_untracked_doi_replaces_old_data(monkeypatch):
    _seed(OLD, expired=True)
    _allowed_author(monkeypatch)
    _altmetric_replies(monkeypatch, (404, ""))

    result = sc.fetch_altmetric_score(DOI)

    assert (result.found, result.score) == (True, None)
    assert result.last_fetched_result == sc.FETCH_RESULT_SUCCESS
    assert _entry()["details"] == {"doi": DOI, "score": None}
    assert "warning" not in _entry()
    assert _ttl() > timedelta(days=13)


def test_warning_entry_expires_before_the_next_daily_run(monkeypatch):
    _allowed_author(monkeypatch)
    _altmetric_replies(monkeypatch, (503, ""))

    sc.fetch_altmetric_score(DOI)

    assert _ttl() <= timedelta(hours=12)


def test_api_response_does_not_expose_the_warning(monkeypatch):
    from src.serve import app

    _seed(OLD, expired=True)
    _allowed_author(monkeypatch)
    _altmetric_replies(monkeypatch, (503, ""))

    response = app.test_client().get(f"/altmetric/{DOI}")

    assert response.status_code == 200
    assert set(response.json) == {
        *OLD["details"],
        "last_fetch",
        "last_successful_fetch",
        "last_fetched_result",
    }


@pytest.fixture
def revalidate(monkeypatch):
    """Import the script without keeping its root logging changes."""
    monkeypatch.syspath_prepend(str(Path(__file__).parent.parent / "scripts"))
    handlers, level = logging.root.handlers[:], logging.root.level
    module = importlib.import_module("revalidate_doi_metrics")
    logging.root.handlers[:] = handlers
    logging.root.setLevel(level)
    return module


@pytest.mark.parametrize(
    ("scholar", "scholar_calls"),
    [
        ({"found": True, "citations": 7}, 0),
        ({"found": True, "citations": 7, "warning": "blocked"}, 1),
        (None, 1),
    ],
)
def test_altmetric_warning_alone_does_not_force_scholar(
    monkeypatch, revalidate, scholar, scholar_calls
):
    _seed({**OLD, "warning": "Altmetric request failed"})
    if scholar:
        _seed(scholar, prefix="scholar")
    altmetric, forced = [], []
    result = sc.AltmetricResult(doi=DOI, score=5, found=True)
    monkeypatch.setattr(revalidate, "_all_dois_from_scholar_data", lambda: {DOI})
    monkeypatch.setattr(revalidate, "fetch_crossref_for_api", lambda *_a, **_k: None)
    monkeypatch.setattr(
        revalidate, "fetch_altmetric_score", lambda doi, **_k: altmetric.append(doi) or result
    )
    monkeypatch.setattr(
        revalidate,
        "fetch_google_scholar_citations",
        lambda doi, **_k: (
            forced.append(doi) or sc.ScholarCitationsResult(doi=doi, citations=7, found=True)
        ),
    )

    assert revalidate.main() == 0

    assert altmetric == [DOI]
    assert len(forced) == scholar_calls
