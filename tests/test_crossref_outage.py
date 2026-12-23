"""A transient Crossref failure must not replace cached successful data."""

import json
from datetime import datetime, timedelta
from types import SimpleNamespace

import pytest
import requests

from src import crossref as cr
from src import scholar_citations as sc

DOI = "10.1000/outage"
MESSAGE = {"title": ["Title"], "author": [{"given": "Jodie", "family": "Rummer"}]}
RAW = {"status": "ok", "message-type": "work", "message": MESSAGE}


@pytest.fixture(autouse=True)
def _cache_dir(monkeypatch, tmp_path):
    monkeypatch.setattr(sc, "CACHE_DIR", str(tmp_path))


def _seed(prefix: str, value: dict, *, expired: bool = False) -> None:
    sc._write_cache(
        DOI,
        prefix,
        {"last_fetched_result": sc.FETCH_RESULT_SUCCESS, **value},
        cache_seconds=-60 if expired else 3600,
    )


def _seed_crossref(**kwargs) -> None:
    _seed("crossref", {"found": True, "data": RAW}, **kwargs)


def _entry(prefix: str) -> dict:
    cached, _ = sc._read_cache(DOI, prefix)
    assert cached is not None
    return cached


def _ttl(prefix: str) -> timedelta:
    return datetime.fromisoformat(_entry(prefix)["expires_at"]) - datetime.now()


def _outage(monkeypatch) -> None:
    def unavailable(*_args, **_kwargs):
        raise cr.CrossrefUnavailableError("HTTP 503")

    monkeypatch.setattr(sc, "get_crossref_works_response", unavailable)


def _not_found(monkeypatch) -> None:
    monkeypatch.setattr(sc, "get_crossref_works_response", lambda *_a, **_k: None)


def _http(monkeypatch, *, status: int = 200, body: str = "", error=None) -> None:
    def get(*_args, **_kwargs):
        if error:
            raise error
        return SimpleNamespace(
            ok=status < 400, status_code=status, reason="", json=lambda: json.loads(body)
        )

    monkeypatch.setattr(cr._crossref_session, "get", get)


@pytest.mark.parametrize(
    "failure",
    [
        {"status": 503},
        {"status": 429},
        {"status": 403},
        {"error": requests.Timeout("slow")},
        {"body": "<html>"},
    ],
)
def test_transient_http_failures_raise(monkeypatch, failure):
    _http(monkeypatch, **failure)

    with pytest.raises(cr.CrossrefUnavailableError):
        cr.get_crossref_works_response(DOI, force_refresh=True)
    assert cr.fetch_crossref_details(DOI, force_refresh=True) is None


@pytest.mark.parametrize("status", [404, 410])
def test_definitive_not_found_returns_none(monkeypatch, status):
    _http(monkeypatch, status=status)

    assert cr.get_crossref_works_response(DOI, force_refresh=True) is None


@pytest.mark.parametrize("expired", [False, True])
def test_crossref_api_keeps_previous_data_during_outage(monkeypatch, expired):
    _seed_crossref(expired=expired)
    previous = _entry("crossref")["last_successful_fetch"]
    _outage(monkeypatch)

    result = sc.fetch_crossref_for_api(DOI, force_refresh=True)

    assert (result.found, result.data) == (True, RAW)
    assert result.last_successful_fetch == previous
    assert result.last_fetched_result == sc.FETCH_RESULT_ERROR
    assert _entry("crossref")["data"] == RAW
    assert _ttl("crossref") <= timedelta(days=1)


def test_non_ok_crossref_body_is_transient(monkeypatch):
    _seed_crossref()
    monkeypatch.setattr(sc, "get_crossref_works_response", lambda *_a, **_k: {"status": "failed"})

    assert sc.fetch_crossref_for_api(DOI, force_refresh=True).data == RAW
    assert sc.get_crossref_metadata_cached(DOI, force_refresh=True).title == "Title"


def test_crossref_api_replaces_data_on_definitive_not_found(monkeypatch):
    _seed_crossref()
    _not_found(monkeypatch)

    result = sc.fetch_crossref_for_api(DOI, force_refresh=True)

    assert result.found is False
    assert result.last_fetched_result == sc.FETCH_RESULT_NOT_FOUND
    assert _entry("crossref")["data"] is None


def test_crossref_api_without_previous_data_retries_within_a_day(monkeypatch):
    _outage(monkeypatch)

    result = sc.fetch_crossref_for_api(DOI)

    assert (result.found, result.data) == (False, None)
    assert result.last_fetched_result == sc.FETCH_RESULT_ERROR
    assert _ttl("crossref") <= timedelta(days=1)


def test_cached_crossref_error_is_not_treated_as_not_found(monkeypatch):
    _seed(
        "crossref",
        {"found": False, "data": None, "last_fetched_result": sc.FETCH_RESULT_ERROR},
    )
    _seed("altmetric", {"found": True, "score": 5, "details": {"score": 5}}, expired=True)
    _outage(monkeypatch)

    assert sc.fetch_altmetric_score(DOI).score == 5


@pytest.mark.parametrize("force_refresh", [False, True])
def test_scholar_uses_stale_crossref_metadata(monkeypatch, force_refresh):
    _seed_crossref(expired=True)
    _seed("scholar", {"found": True, "citations": 7}, expired=True)
    _outage(monkeypatch)
    monkeypatch.setattr(sc, "_scholar_search_with_proxy_retries", lambda *_a: (9, False))

    assert sc.fetch_google_scholar_citations(DOI, force_refresh=force_refresh).citations == 9


@pytest.mark.parametrize("force_refresh", [False, True])
def test_scholar_keeps_citations_without_crossref_metadata(monkeypatch, force_refresh):
    _seed("scholar", {"found": True, "citations": 7}, expired=True)
    previous = _entry("scholar")["last_successful_fetch"]
    _outage(monkeypatch)

    result = sc.fetch_google_scholar_citations(DOI, force_refresh=force_refresh)

    assert (result.found, result.citations) == (True, 7)
    assert result.last_successful_fetch == previous
    assert result.last_fetched_result == sc.FETCH_RESULT_ERROR
    assert result.warning
    assert _entry("scholar")["citations"] == 7
    assert _ttl("scholar") <= timedelta(days=1)


@pytest.mark.parametrize("force_refresh", [False, True])
def test_altmetric_keeps_score_without_crossref_metadata(monkeypatch, force_refresh):
    _seed("altmetric", {"found": True, "score": 5, "details": {"score": 5}}, expired=True)
    previous = _entry("altmetric")["last_successful_fetch"]
    _outage(monkeypatch)

    result = sc.fetch_altmetric_score(DOI, force_refresh=force_refresh)

    assert (result.found, result.score, result.details) == (True, 5, {"score": 5})
    assert result.last_successful_fetch == previous
    assert result.last_fetched_result == sc.FETCH_RESULT_ERROR
    assert _entry("altmetric")["details"] == {"score": 5}
    assert _ttl("altmetric") <= timedelta(days=1)


@pytest.mark.parametrize(
    ("fetch", "prefix"),
    [
        (sc.fetch_altmetric_score, "altmetric"),
        (sc.fetch_google_scholar_citations, "scholar"),
    ],
)
def test_outage_without_previous_data_caches_nothing(monkeypatch, fetch, prefix):
    _outage(monkeypatch)

    result = fetch(DOI)

    assert result.found is False
    assert result.last_fetched_result == sc.FETCH_RESULT_ERROR
    assert result.error_reason
    assert sc._read_cache(DOI, prefix) == (None, True)


@pytest.mark.parametrize(
    ("fetch", "prefix"),
    [
        (sc.fetch_altmetric_score, "altmetric"),
        (sc.fetch_google_scholar_citations, "scholar"),
    ],
)
def test_cached_allowlist_rejection_survives_outage(monkeypatch, fetch, prefix):
    reason = "Author not in allowlist"
    _seed(prefix, {"found": False, "error_reason": reason})
    _outage(monkeypatch)

    result = fetch(DOI)

    assert (result.found, result.error_reason) == (False, reason)


def test_revalidation_sequence_during_outage_keeps_every_entry(monkeypatch):
    """Phase 2 of revalidate_doi_metrics.py: forced Crossref, Altmetric, forced Scholar."""
    _seed_crossref()
    _seed("altmetric", {"found": True, "score": 5, "details": {"score": 5}})
    _seed("scholar", {"found": True, "citations": 7})
    _outage(monkeypatch)
    monkeypatch.setattr(sc, "_scholar_search_with_proxy_retries", lambda *_a: None)

    assert sc.fetch_crossref_for_api(DOI, force_refresh=True).found
    assert sc.fetch_altmetric_score(DOI).found
    assert sc.fetch_google_scholar_citations(DOI, force_refresh=True).citations == 7
    assert _entry("crossref")["data"] == RAW
    assert _entry("scholar")["citations"] == 7


def test_scholar_block_is_reported_over_an_older_crossref_warning(monkeypatch):
    """revalidate_doi_metrics.py matches this text to stop calling a blocked Scholar."""
    _seed_crossref()
    _seed("scholar", {"found": True, "citations": 7, "warning": "Crossref request failed"})
    monkeypatch.setattr(sc, "get_crossref_works_response", lambda *_a, **_k: RAW)
    monkeypatch.setattr(sc, "_scholar_search_with_proxy_retries", lambda *_a: None)

    result = sc.fetch_google_scholar_citations(DOI, force_refresh=True)

    assert result.citations == 7
    assert "blocked requests on all proxies" in result.warning
    assert "blocked requests on all proxies" in _entry("scholar")["warning"]


def test_crossref_outage_does_not_report_an_older_scholar_block(monkeypatch):
    blocked = "Google Scholar blocked requests on all proxies (CAPTCHA/IP block)"
    _seed("scholar", {"found": True, "citations": 7, "warning": blocked})
    _outage(monkeypatch)

    result = sc.fetch_google_scholar_citations(DOI, force_refresh=True)

    assert result.citations == 7
    assert "blocked" not in result.warning


NON_OBJECT_BODIES = ['["x"]', '"x"', "1", "null"]


@pytest.mark.parametrize("body", NON_OBJECT_BODIES)
def test_non_object_body_is_unavailable(monkeypatch, body):
    _http(monkeypatch, body=body)

    with pytest.raises(cr.CrossrefUnavailableError):
        cr.get_crossref_works_response(DOI)
    assert cr.fetch_crossref_details(DOI) is None


@pytest.mark.parametrize("body", NON_OBJECT_BODIES)
def test_non_object_body_keeps_cached_data(monkeypatch, body):
    _seed_crossref(expired=True)
    _http(monkeypatch, body=body)

    result = sc.fetch_crossref_for_api(DOI)

    assert result.found
    assert result.data == RAW
    assert result.last_fetched_result == sc.FETCH_RESULT_ERROR
    assert _entry("crossref")["data"] == RAW
