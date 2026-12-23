"""An upstream outage with nothing cached is a 503, not a verdict on the publication (issue 156)."""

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
