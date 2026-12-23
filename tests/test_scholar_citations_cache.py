import json
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from src import scholar_citations as sc
from src.doi_utils import normalize_doi


def test_doi_metrics_cache_round_trips_special_character_doi(monkeypatch, tmp_path):
    monkeypatch.setattr(sc, "CACHE_DIR", str(tmp_path))
    doi = "10.1002/(SICI)1099-0844:199912"

    cache_path = sc._doi_metrics_cache_file(doi, "scholar")
    assert cache_path is not None
    assert cache_path.parent == tmp_path.resolve()
    assert cache_path.name.startswith("scholar_10.1002_")
    assert "/" not in cache_path.name
    assert ":" not in cache_path.name
    assert "(" not in cache_path.name

    sc._write_cache(
        doi,
        "scholar",
        {"found": True, "citations": 7, "last_fetched_result": sc.FETCH_RESULT_SUCCESS},
    )

    cached, expired = sc._read_cache(doi, "scholar")
    assert expired is False
    assert cached is not None
    assert cached["doi"] == normalize_doi(doi)
    assert cached["citations"] == 7


def test_list_cached_dois_with_scholar_cache_prefers_json_doi(monkeypatch, tmp_path):
    monkeypatch.setattr(sc, "CACHE_DIR", str(tmp_path))
    doi = "10.1234/has_under_score"
    cache_path = tmp_path / "scholar_10.1234_has_underscore.json"
    cache_path.write_text(json.dumps({"doi": doi}), encoding="utf-8")

    assert sc.list_cached_dois_with_scholar_cache() == {doi}


def test_list_cached_dois_with_scholar_cache_falls_back_to_encoded_filename(monkeypatch, tmp_path):
    monkeypatch.setattr(sc, "CACHE_DIR", str(tmp_path))
    doi = "10.1002/(sici)1099-0844"
    safe = sc._normalize_doi_for_cache(doi)
    cache_path = tmp_path / f"scholar_{safe}.json"
    cache_path.write_text("{not json", encoding="utf-8")

    assert sc.list_cached_dois_with_scholar_cache() == {normalize_doi(doi)}


def test_list_cached_dois_with_scholar_cache_falls_back_for_non_object_json(monkeypatch, tmp_path):
    monkeypatch.setattr(sc, "CACHE_DIR", str(tmp_path))
    doi = "10.1002/(sici)1099-0844"
    safe = sc._normalize_doi_for_cache(doi)
    cache_path = tmp_path / f"scholar_{safe}.json"
    cache_path.write_text("[]", encoding="utf-8")

    assert sc.list_cached_dois_with_scholar_cache() == {normalize_doi(doi)}


def test_read_cache_treats_non_object_json_as_miss(monkeypatch, tmp_path):
    monkeypatch.setattr(sc, "CACHE_DIR", str(tmp_path))
    doi = "10.1002/(sici)1099-0844"
    cache_path = sc._doi_metrics_cache_file(doi, "scholar")
    assert cache_path is not None
    cache_path.write_text("[]", encoding="utf-8")

    cached, expired = sc._read_cache(doi, "scholar")

    assert cached is None
    assert expired is True


def test_read_cache_treats_malformed_expiration_as_miss(monkeypatch, tmp_path):
    monkeypatch.setattr(sc, "CACHE_DIR", str(tmp_path))
    doi = "10.1002/(sici)1099-0844"
    cache_path = sc._doi_metrics_cache_file(doi, "scholar")
    assert cache_path is not None
    cache_path.write_text(json.dumps({"expires_at": 123, "doi": doi}), encoding="utf-8")

    cached, expired = sc._read_cache(doi, "scholar")

    assert cached is None
    assert expired is True


def test_read_cache_accepts_timezone_aware_expiration(monkeypatch, tmp_path):
    monkeypatch.setattr(sc, "CACHE_DIR", str(tmp_path))
    doi = "10.1002/(sici)1099-0844"
    cache_path = sc._doi_metrics_cache_file(doi, "scholar")
    assert cache_path is not None
    expires_at = (datetime.now(timezone.utc) + timedelta(days=1)).isoformat().replace("+00:00", "Z")
    cache_path.write_text(json.dumps({"expires_at": expires_at, "doi": doi}), encoding="utf-8")

    cached, expired = sc._read_cache(doi, "scholar")

    assert cached is not None
    assert expired is False


def test_cache_listing_helpers_skip_non_string_doi_fields(monkeypatch, tmp_path):
    monkeypatch.setattr(sc, "CACHE_DIR", str(tmp_path))
    old_fetch = (datetime.now(timezone.utc) - timedelta(days=2)).isoformat()
    (tmp_path / "scholar_bad-success.json").write_text(
        json.dumps({"doi": 123, "found": True, "fetched_at": old_fetch}),
        encoding="utf-8",
    )
    (tmp_path / "altmetric_bad-warning.json").write_text(
        json.dumps({"doi": ["not", "a", "doi"], "warning": "blocked"}),
        encoding="utf-8",
    )

    assert sc.list_cached_successful_dois() == set()
    assert sc.list_cached_dois_with_warning() == set()
    assert sc.list_cached_successful_dois_older_than(60) == set()


def test_list_cached_successful_dois_accepts_legacy_special_character_filename(
    monkeypatch, tmp_path
):
    monkeypatch.setattr(sc, "CACHE_DIR", str(tmp_path))
    doi = "10.1002/(sici)1099-0844"
    legacy_safe = normalize_doi(doi).replace("/", "_").replace(":", "_")
    cache_path = tmp_path / f"scholar_{legacy_safe}.json"
    cache_path.write_text(
        json.dumps(
            {
                "doi": doi,
                "found": True,
                "expires_at": (datetime.now() + timedelta(days=1)).isoformat(),
            }
        ),
        encoding="utf-8",
    )

    assert sc.list_cached_successful_dois() == {normalize_doi(doi)}


def test_scholar_empty_proxy_chain_logs_warning(monkeypatch, caplog):
    monkeypatch.setattr(sc, "get_request_proxy_chain", lambda: [])
    monkeypatch.setattr(sc, "get_request_proxy_chain_summary", lambda: "none")

    result = sc._scholar_search_with_proxy_retries("10.1000/example", {})

    assert result is None
    assert "proxy chain is empty" in caplog.text


def test_scholar_request_exception_preserves_previous_success(monkeypatch, tmp_path):
    monkeypatch.setattr(sc, "CACHE_DIR", str(tmp_path))
    doi = "10.1000/example"
    sc._write_cache(
        doi,
        "scholar",
        {"found": True, "citations": 7, "last_fetched_result": sc.FETCH_RESULT_SUCCESS},
    )
    previous_cache, _ = sc._read_cache(doi, "scholar")
    assert previous_cache is not None
    previous_successful_fetch = previous_cache["last_successful_fetch"]

    monkeypatch.setattr(
        sc,
        "get_crossref_metadata_cached",
        lambda *_args, **_kwargs: SimpleNamespace(
            authors=["Allowed Rummer"],
            author_families=["Rummer"],
            title="Example title",
        ),
    )

    def raise_request_exception(*_args, **_kwargs):
        raise sc.requests.RequestException("network down")

    monkeypatch.setattr(sc._scholar_session, "get", raise_request_exception)
    monkeypatch.setattr(sc, "get_request_proxy_chain", lambda: [None])

    result = sc.fetch_google_scholar_citations(doi, force_refresh=True)
    cached, _ = sc._read_cache(doi, "scholar")

    assert result.citations == 7
    assert result.last_successful_fetch == previous_successful_fetch
    assert result.last_fetched_result == sc.FETCH_RESULT_BLOCKED
    assert cached is not None
    assert cached["citations"] == 7
    assert cached["last_successful_fetch"] == previous_successful_fetch


def _old_entry(tmp_path, stem, prefix="scholar", **data):
    path = tmp_path / f"{prefix}_{stem}.json"
    expires = (datetime.now() + timedelta(days=1)).isoformat()
    path.write_text(json.dumps({"found": True, "expires_at": expires, **data}))
    return path


@pytest.mark.parametrize(
    "doi", ["10.1234/a_b", "10.1234/a/b", "10.1234/a:b", "10.1002/(sici)1099-0844:1"]
)
def test_filename_converts_back_to_the_doi(monkeypatch, tmp_path, doi):
    monkeypatch.setattr(sc, "CACHE_DIR", str(tmp_path))
    name = sc._doi_metrics_cache_file(doi, "scholar").name

    assert sc._doi_from_cache_filename(name, "scholar") == doi


def test_similar_dois_keep_separate_entries(monkeypatch, tmp_path):
    monkeypatch.setattr(sc, "CACHE_DIR", str(tmp_path))
    dois = ["10.1234/a_b", "10.1234/a/b", "10.1234/a:b"]
    for citations, doi in enumerate(dois):
        sc._write_cache(doi, "scholar", {"found": True, "citations": citations})

    assert [sc._read_cache(doi, "scholar")[0]["citations"] for doi in dois] == [0, 1, 2]


@pytest.mark.parametrize("stored", [None, "10.1234/a/b"])
def test_old_filename_is_still_read_until_a_new_one_is_written(monkeypatch, tmp_path, stored):
    monkeypatch.setattr(sc, "CACHE_DIR", str(tmp_path))
    _old_entry(tmp_path, "10.1234_a_b", citations=5, **({"doi": stored} if stored else {}))

    assert sc._read_cache("10.1234/a/b", "scholar")[0]["citations"] == 5
    assert sc.scholar_fetched_at("10.1234/a/b") is not None

    sc._write_cache("10.1234/a/b", "scholar", {"found": True, "citations": 6})
    assert sc._read_cache("10.1234/a/b", "scholar")[0]["citations"] == 6


def test_old_filename_of_another_doi_is_not_read(monkeypatch, tmp_path):
    monkeypatch.setattr(sc, "CACHE_DIR", str(tmp_path))
    _old_entry(tmp_path, "10.1234_a_b", doi="10.1234/a_b")

    assert sc._read_cache("10.1234/a/b", "scholar") == (None, True)
    assert sc.scholar_fetched_at("10.1234/a/b") is None


@pytest.mark.parametrize("prefix", ["scholar", "altmetric"])
def test_newer_file_stops_an_old_warning_being_retried(monkeypatch, tmp_path, prefix):
    monkeypatch.setattr(sc, "CACHE_DIR", str(tmp_path))
    doi = "10.1234/a/b"
    _old_entry(tmp_path, "10.1234_a_b", prefix, doi=doi, warning="blocked")
    assert sc.list_cached_dois_with_warning() == {doi}

    sc._write_cache(doi, prefix, {"found": True})
    assert sc.list_cached_dois_with_warning() == set()

    sc._write_cache(doi, prefix, {"found": True, "warning": "blocked again"})
    assert sc.list_cached_dois_with_warning() == {doi}
