"""An upstream outage with nothing cached is a 503, not a verdict on the publication (issue 156)."""

import json
from datetime import datetime, timedelta

import pytest

from src import scholar_citations as sc
from src import serve
from src.crossref import CrossrefUnavailableError

DOI = "10.1000/outage"
ROUTES = ["altmetric", "google-citations", "crossref"]


class Clock(datetime):
    current = datetime(2026, 1, 1)

    @classmethod
    def now(cls, tz=None):
        return cls.current


@pytest.fixture(autouse=True)
def _isolated(monkeypatch, tmp_path):
    monkeypatch.setattr(sc, "CACHE_DIR", str(tmp_path))
    monkeypatch.setattr(sc, "datetime", Clock)
    monkeypatch.setattr(Clock, "current", datetime(2026, 1, 1))


def _crossref(monkeypatch, outcome):
    def works(*_args, **_kwargs):
        if isinstance(outcome, Exception):
            raise outcome
        return outcome

    monkeypatch.setattr(sc, "get_crossref_works_response", works)


def _get(route):
    return serve.app.test_client().get(f"/{route}/{DOI}")


@pytest.mark.parametrize("route", ROUTES)
def test_outage_with_nothing_cached_is_503(monkeypatch, route):
    _crossref(monkeypatch, CrossrefUnavailableError("down"))

    # Twice: the second answer may come from the cache
    for response in (_get(route), _get(route)):
        assert response.status_code == 503
        assert response.headers["Retry-After"] == "300"
        assert response.headers["Cache-Control"] == "no-store"
        assert "ETag" not in response.headers
        assert response.json["last_fetched_result"] == "error"
        assert "allowlist" not in response.json["error"]
        assert "not found" not in response.json["error"]


@pytest.mark.parametrize("route", ROUTES)
def test_retrying_after_retry_after_reaches_crossref_again(monkeypatch, route):
    _crossref(monkeypatch, CrossrefUnavailableError("down"))
    retry_after = int(_get(route).headers["Retry-After"])

    Clock.current += timedelta(seconds=retry_after + 1)
    _crossref(monkeypatch, None)  # recovered: Crossref does not have the DOI

    response = _get(route)
    assert response.status_code == (404 if route == "crossref" else 401)
    assert "Retry-After" not in response.headers


@pytest.mark.parametrize("route", ROUTES)
def test_unknown_doi_is_still_rejected(monkeypatch, route):
    _crossref(monkeypatch, None)

    for response in (_get(route), _get(route)):
        assert response.status_code == (404 if route == "crossref" else 401)
        assert "Retry-After" not in response.headers


@pytest.mark.parametrize("route", ["altmetric", "google-citations"])
def test_other_authors_are_still_rejected(monkeypatch, route):
    _crossref(monkeypatch, {"status": "ok", "message": {"author": [{"family": "Unrelated"}]}})

    response = _get(route)

    assert response.status_code == 401
    assert "Retry-After" not in response.headers


def _v1_2_31_entry(prefix, **fields):
    """A file as v1.2.31 wrote it after a failed Crossref request (or a 404)."""
    now = Clock.current
    days = 30 if prefix == "crossref" else 14
    sc._doi_metrics_cache_file(DOI, prefix).write_text(
        json.dumps(
            {
                "found": False,
                **fields,
                "expires_at": (now + timedelta(days=days)).isoformat(),
                "fetched_at": now.isoformat(),
                "doi": DOI,
            }
        )
    )


def _v1_2_31_rejection(prefix):
    value = {"score": None, "details": None} if prefix == "altmetric" else {"citations": None}
    _v1_2_31_entry(
        prefix,
        **value,
        error_reason="Crossref returned no metadata (API error or DOI not found)",
        last_fetched_result="not_found",
    )


def _count_crossref(monkeypatch, outcome):
    calls = []

    def works(*_args, **_kwargs):
        calls.append(1)
        if isinstance(outcome, Exception):
            raise outcome
        return outcome

    monkeypatch.setattr(sc, "get_crossref_works_response", works)
    return calls


def test_v1_2_31_crossref_error_expires_after_five_minutes(monkeypatch):
    _v1_2_31_entry(
        "crossref",
        data=None,
        error_reason="Crossref API error or DOI not found",
        last_fetched_result="error",
    )
    calls = _count_crossref(monkeypatch, None)

    Clock.current += timedelta(minutes=5)
    assert _get("crossref").status_code == 503
    assert not calls

    Clock.current += timedelta(seconds=1)
    assert _get("crossref").status_code == 404
    assert len(calls) == 1


@pytest.mark.parametrize(("route", "prefix"), [("altmetric",) * 2, ("google-citations", "scholar")])
def test_v1_2_31_rejection_is_checked_with_crossref_once(monkeypatch, route, prefix):
    _v1_2_31_rejection(prefix)
    calls = _count_crossref(monkeypatch, None)  # Crossref does not have the DOI

    assert _get(route).status_code == 401
    Clock.current += timedelta(days=13)
    assert _get(route).status_code == 401
    assert len(calls) == 1

    # The rejection written now keeps the usual 14 days
    Clock.current += timedelta(days=2)
    assert _get(route).status_code == 401
    assert len(calls) == 2


@pytest.mark.parametrize(("route", "prefix"), [("altmetric",) * 2, ("google-citations", "scholar")])
def test_v1_2_31_rejection_is_not_repeated_during_an_outage(monkeypatch, route, prefix):
    _v1_2_31_rejection(prefix)
    _crossref(monkeypatch, CrossrefUnavailableError("down"))

    assert _get(route).status_code == 503


@pytest.mark.parametrize(("route", "prefix"), [("altmetric",) * 2, ("google-citations", "scholar")])
def test_v1_2_31_non_ok_body_entry_is_not_trusted(monkeypatch, route, prefix):
    _v1_2_31_entry(
        "crossref",
        data=None,
        error_reason="Crossref API returned no data or non-OK status",
        last_fetched_result="not_found",
    )
    _v1_2_31_rejection(prefix)
    calls = _count_crossref(monkeypatch, None)

    Clock.current += timedelta(minutes=6)
    assert _get(route).status_code == 401
    assert len(calls) == 1
