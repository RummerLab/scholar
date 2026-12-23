"""Only a successful Crossref title search with no match may be cached as a miss."""

import json
from types import SimpleNamespace

import pytest
import requests

from src import crossref as cr

TITLE = "Coral reef fishes in a warming ocean"
AUTHOR = "Rummer"
DOI = "10.1000/title"


def _work(family: str = AUTHOR, doi: str = DOI) -> dict:
    return {"DOI": doi, "title": [TITLE], "author": [{"family": family}]}


def _body(*items: dict) -> str:
    return json.dumps({"status": "ok", "message": {"items": list(items)}})


@pytest.fixture(autouse=True)
def _title_cache(monkeypatch, tmp_path):
    monkeypatch.setattr(cr, "_CACHE_ROOT", str(tmp_path))
    monkeypatch.setattr(cr, "_crossref_title_cache", None)
    monkeypatch.setattr(cr, "_logged_failures", set())


def _restart(monkeypatch) -> None:
    """Forget the in-memory cache so the next search reads the file."""
    monkeypatch.setattr(cr, "_crossref_title_cache", None)


def _crossref(monkeypatch, *replies) -> list[int]:
    """Answer successive requests with (status, body) pairs or raised exceptions."""
    queue = list(replies)
    calls: list[int] = []

    def get(*_args, **_kwargs):
        calls.append(1)
        reply = queue.pop(0)
        if isinstance(reply, Exception):
            raise reply
        status, body = reply
        return SimpleNamespace(
            ok=status < 400, status_code=status, reason="", json=lambda: json.loads(body)
        )

    monkeypatch.setattr(cr._crossref_session, "get", get)
    return calls


@pytest.mark.parametrize(
    "failure",
    [
        (429, ""),
        (503, ""),
        (404, ""),
        requests.Timeout("slow"),
        (200, "<html>"),
        (200, "{}"),
        (200, '{"message": null}'),
        (200, '{"message": {}}'),
    ],
)
def test_failed_search_is_retried(monkeypatch, failure):
    calls = _crossref(monkeypatch, failure, (200, _body(_work())))

    assert cr.search_doi_by_title(TITLE, AUTHOR) is None
    _restart(monkeypatch)

    assert cr.search_doi_by_title(TITLE, AUTHOR) == DOI
    assert len(calls) == 2


@pytest.mark.parametrize(
    ("items", "author"),
    [
        ([], AUTHOR),
        ([_work("Someone")], AUTHOR),
        ([{"author": []}], ""),
    ],
)
def test_search_without_a_match_is_cached(monkeypatch, items, author):
    calls = _crossref(monkeypatch, (200, _body(*items)))

    assert cr.search_doi_by_title(TITLE, author) is None
    _restart(monkeypatch)

    assert cr.search_doi_by_title(TITLE, author) is None
    assert len(calls) == 1


def test_unversioned_cache_entries_are_searched_again(monkeypatch):
    cache_file = cr._title_cache_file()
    cache_file.parent.mkdir(parents=True)
    legacy = {cr._cache_key(TITLE, AUTHOR): None, cr._cache_key("Found", AUTHOR): "10.1000/old"}
    cache_file.write_text(json.dumps(legacy), encoding="utf-8")
    calls = _crossref(monkeypatch, (200, _body()), (200, _body()))

    assert cr.search_doi_by_title("Found", AUTHOR) is None
    assert cr.search_doi_by_title(TITLE, AUTHOR) is None
    assert len(calls) == 2

    # The re-checked miss is now trusted
    _restart(monkeypatch)
    assert cr.search_doi_by_title(TITLE, AUTHOR) is None
    assert len(calls) == 2


@pytest.mark.parametrize("contents", ["not json", "[]"])
def test_miss_is_cached_after_an_unreadable_cache_file(monkeypatch, contents):
    cache_file = cr._title_cache_file()
    cache_file.parent.mkdir(parents=True)
    cache_file.write_text(contents, encoding="utf-8")
    calls = _crossref(monkeypatch, (200, _body()))

    assert cr.search_doi_by_title(TITLE, AUTHOR) is None
    _restart(monkeypatch)

    assert cr.search_doi_by_title(TITLE, AUTHOR) is None
    assert len(calls) == 1


@pytest.mark.parametrize("version", [2, 3])
def test_looser_matches_are_searched_again_but_misses_hold(monkeypatch, version):
    cache_file = cr._title_cache_file()
    cache_file.parent.mkdir(parents=True)
    old = {
        "_version": version,
        cr._cache_key(TITLE, AUTHOR): None,
        cr._cache_key("Found", AUTHOR): "10.1000/old",
    }
    cache_file.write_text(json.dumps(old), encoding="utf-8")
    calls = _crossref(monkeypatch, (200, _body()))

    assert cr.search_doi_by_title(TITLE, AUTHOR) is None
    assert not calls
    assert cr.search_doi_by_title("Found", AUTHOR) is None
    assert len(calls) == 1
