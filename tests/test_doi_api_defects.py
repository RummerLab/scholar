"""Author matching, ETags and cache filename collisions (issue 157)."""

import json
from datetime import datetime, timedelta

import pytest

from src import scholar_citations as sc
from src import serve


@pytest.fixture(autouse=True)
def cache_dir(monkeypatch, tmp_path):
    monkeypatch.setattr(sc, "CACHE_DIR", str(tmp_path))


@pytest.mark.parametrize(
    "name",
    [
        "Jodie Rummer",
        "Rummer JL",
        "Rummer J.",
        "J. L. Rummer",
        "Rummer, Jodie",
        "JODIE RUMMER",
        "Nicholas C. Wu",
        "Wu NC",
        "Brock J. Bergseth, PhD",
        "Jodie Smith-Rummer",
        "Rummer\u2010Smith, A.",
        "José Ñandú Wu",
        "Nicholas Wu Jr.",
    ],
)
def test_allowed_surnames_match(name):
    assert sc._authors_contain_allowed([name])


@pytest.mark.parametrize(
    "name",
    [
        "A Drummer",
        "A Wurtsbaugh",
        "Wuebbles, D.",
        "Swuste P",
        "Wu Zhang",
        "Rummer Jones",
        "Li Wuñez",
        "Li Wu\u0308",
        "",
    ],
)
def test_other_names_do_not_match(name):
    assert not sc._authors_contain_allowed([name])


@pytest.mark.parametrize(
    ("families", "expected"),
    [(["Drummer", "Wurtsbaugh"], False), (["van Rummer"], True), (["Smith", "Wu"], True)],
)
def test_family_list_uses_whole_surnames(families, expected):
    assert sc._authors_contain_allowed(None, families) is expected


URL = "/crossref/10.1234/ok"


@pytest.fixture
def client(monkeypatch):
    raw = {"status": "ok", "message": {"title": ["t"]}}
    monkeypatch.setattr(sc, "get_crossref_works_response", lambda *_a, **_k: raw)
    return serve.app.test_client()


@pytest.fixture
def ticking(monkeypatch):
    """Every datetime.now() in the cache code is a second later than the last."""

    class Ticking(datetime):
        ticks = 0

        @classmethod
        def now(cls, tz=None):
            cls.ticks += 1
            return datetime(2026, 1, 1, tzinfo=tz) + timedelta(seconds=cls.ticks)

    monkeypatch.setattr(sc, "datetime", Ticking)


def test_etag_is_the_same_on_the_first_and_cached_response(client, ticking):
    first, second = client.get(URL), client.get(URL)

    assert first.json["last_fetch"] == second.json["last_fetch"]
    assert first.headers["ETag"] == second.headers["ETag"]


@pytest.mark.parametrize(
    ("result", "warning"), [((3, False), None), (None, "blocked requests on all proxies")]
)
def test_scholar_returns_the_stored_timestamp(monkeypatch, ticking, result, warning):
    crossref = sc.crossref_response_from_message({"author": [{"family": "Rummer"}]})
    monkeypatch.setattr(sc, "get_crossref_metadata_cached", lambda *_a, **_k: crossref)
    monkeypatch.setattr(sc, "_scholar_search_with_proxy_retries", lambda *_a: result)

    first = sc.fetch_google_scholar_citations("10.1234/ok")
    second = sc.fetch_google_scholar_citations("10.1234/ok")

    assert first.last_fetch == second.last_fetch
    assert bool(first.warning) == bool(warning)


@pytest.mark.parametrize("header", ["{}", "W/{}", '"other", W/{}', 'W/"other", {}', "*"])
def test_weak_and_listed_etags_get_304(client, header):
    etag = client.get(URL).headers["ETag"]

    response = client.get(URL, headers={"If-None-Match": header.format(etag)})

    assert response.status_code == 304


def test_other_etags_get_200(client):
    client.get(URL)

    assert client.get(URL, headers={"If-None-Match": 'W/"other"'}).status_code == 200


def test_colliding_filename_is_not_used_for_another_doi():
    sc._write_cache("10.1234/a_b", "scholar", {"found": True, "citations": 99})

    assert sc._read_cache("10.1234/a/b", "scholar") == (None, True)
    assert sc._read_cache("10.1234/A_B", "scholar")[0]["citations"] == 99


@pytest.mark.parametrize("stored", [None, "10.1234/a/b", "10.1234/A%5Fb"])
def test_stored_doi_is_compared_after_normalising_and_may_be_absent(stored):
    data = {"found": True, "expires_at": (datetime.now() + timedelta(days=1)).isoformat()}
    if stored:
        data["doi"] = stored
    sc._doi_metrics_cache_file("10.1234/a_b", "scholar").write_text(json.dumps(data))

    cached, _ = sc._read_cache("10.1234/a_b", "scholar")

    assert (cached is None) == (stored == "10.1234/a/b")
