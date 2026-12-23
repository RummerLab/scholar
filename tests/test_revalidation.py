"""scripts/revalidate_doi_metrics.py: what gets refetched, in what order, and the exit code (155)."""

import importlib
import json
import logging
from datetime import datetime, timedelta
from pathlib import Path

import pytest

from src import scholar_citations as sc
from src.excluded_dois import add_exclusions

BLOCKED = "Google Scholar blocked requests on all proxies (CAPTCHA/IP block)"


@pytest.fixture
def script(monkeypatch, tmp_path):
    """The script with fake lookups; ``script.calls`` records what each one was asked for."""
    monkeypatch.setattr(sc, "CACHE_DIR", str(tmp_path / "cache"))
    monkeypatch.setenv("SCHOLAR_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.syspath_prepend(str(Path(__file__).parent.parent / "scripts"))
    handlers, level = logging.root.handlers[:], logging.root.level
    module = importlib.import_module("revalidate_doi_metrics")
    logging.root.handlers[:] = handlers
    logging.root.setLevel(level)

    module.calls = {"scholar": [], "crossref": [], "altmetric": []}
    module.blocked = False
    module.dois = set()

    def scholar(doi, **_kwargs):
        module.calls["scholar"].append(doi)
        if module.blocked:
            count = (sc._read_cache(doi, "scholar")[0] or {}).get("citations")
            _put(doi, "scholar", 0, citations=count, warning=BLOCKED)
            return sc.ScholarCitationsResult(doi=doi, citations=count, found=True, warning=BLOCKED)
        _put(doi, "scholar", 0, citations=1)
        return sc.ScholarCitationsResult(doi=doi, citations=1, found=True)

    def crossref(doi, force_refresh=False):
        module.calls["crossref"].append((doi, force_refresh))

    def altmetric(doi, **_kwargs):
        module.calls["altmetric"].append(doi)
        return sc.AltmetricResult(doi=doi, score=5, found=True)

    monkeypatch.setattr(module, "fetch_google_scholar_citations", scholar)
    monkeypatch.setattr(module, "fetch_crossref_for_api", crossref)
    monkeypatch.setattr(module, "fetch_altmetric_score", altmetric)
    monkeypatch.setattr(module, "_all_dois_from_scholar_data", lambda: module.dois)
    return module


def _put(doi, prefix, age_days, **extra):
    """Write a cache entry without the fields newer code may add."""
    path = sc._doi_metrics_cache_file(doi, prefix)
    fetched = datetime.now() - timedelta(days=age_days)
    path.write_text(
        json.dumps(
            {
                "doi": doi,
                "found": True,
                "fetched_at": fetched.isoformat(),
                "expires_at": (fetched + timedelta(days=14)).isoformat(),
                **extra,
            }
        )
    )
    return path


def _doi(i):
    return f"10.1234/{i:03}"


def _run(script):
    for calls in script.calls.values():
        calls.clear()
    return script.main()


def test_staleness_follows_the_scholar_entry(script):
    script.dois = {_doi(1), _doi(2)}
    _put(_doi(1), "scholar", 1)
    _put(_doi(1), "altmetric", 8)
    _put(_doi(2), "scholar", 8)
    _put(_doi(2), "altmetric", 1)

    for _ in range(3):
        _run(script)
        assert _doi(1) not in script.calls["scholar"]

    assert sc.list_cached_successful_dois_older_than(script.STALE_SECONDS) == set()


@pytest.mark.parametrize(
    ("scholar_extra", "altmetric_extra"),
    [({"warning": "blocked"}, {}), ({}, {"warning": "Altmetric request failed"})],
)
def test_one_scholar_lookup_per_doi_per_run(script, scholar_extra, altmetric_extra):
    script.dois = {_doi(1)}
    _put(_doi(1), "scholar", 8, **scholar_extra)
    _put(_doi(1), "altmetric", 8, **altmetric_extra)

    _run(script)

    assert script.calls["scholar"] == [_doi(1)]


@pytest.mark.parametrize("age", [0, 8])
def test_doi_with_only_altmetric_data_gets_a_scholar_lookup(script, age):
    script.dois = {_doi(1)}
    _put(_doi(1), "altmetric", age)

    _run(script)

    assert script.calls["scholar"] == [_doi(1)]


def test_block_leaves_skipped_entries_untouched(script):
    script.dois = {_doi(i) for i in range(3)}
    paths = [_put(_doi(i), "scholar", 30 - i) for i in range(3)]
    before = [p.read_text() for p in paths]
    script.blocked = True

    assert _run(script) == 0

    assert script.calls["scholar"] == [_doi(0)]
    assert [p.read_text() for p in paths[1:]] == before[1:]
    assert script.calls["crossref"] == [(_doi(0), True), (_doi(1), False), (_doi(2), False)]


def test_backlog_after_a_block_drains_oldest_first_in_capped_runs(script):
    # Oldest DOIs sort last, so alphabetical order would starve them
    script.dois = {_doi(i) for i in range(100)}
    for i in range(100):
        _put(_doi(i), "scholar", 10 + i)
    script.blocked = True
    _run(script)
    assert script.calls["scholar"] == [_doi(99)]

    script.blocked = False
    _run(script)

    # The blocked DOI is retried, then a capped batch of the oldest
    assert script.calls["scholar"] == [_doi(99)] + [_doi(i) for i in range(98, 78, -1)]
    for _ in range(4):
        _run(script)
    assert sc.list_cached_successful_dois_older_than(script.STALE_SECONDS) == set()


def test_never_attempted_dois_go_before_earlier_failures(script):
    script.dois = {_doi(1), _doi(2), _doi(3)}
    _put(_doi(1), "scholar", 1, warning="blocked")
    _put(_doi(2), "scholar", 3, warning="blocked")
    script.blocked = True

    _run(script)
    assert script.calls["scholar"] == [_doi(3)]

    _run(script)
    assert script.calls["scholar"] == [_doi(2)]

    _run(script)
    assert script.calls["scholar"] == [_doi(1)]


def test_entry_without_fetched_at_is_aged_by_the_file(script):
    path = _put(_doi(1), "scholar", 0)
    data = json.loads(path.read_text())
    del data["fetched_at"]
    path.write_text(json.dumps(data))
    assert sc.list_cached_successful_dois_older_than(60) == set()
    assert sc.list_cached_successful_dois_older_than(0) == {_doi(1)}


def _raise(*_args, **_kwargs):
    raise RuntimeError("everything down")


def _unanswered(doi, **_kwargs):
    return sc.AltmetricResult(doi=doi, score=None, found=False, last_fetched_result="error")


def _no_answer(doi, **_kwargs):
    return sc.ScholarCitationsResult(
        doi=doi, citations=None, found=False, last_fetched_result="error"
    )


def test_exit_code_is_nonzero_when_every_lookup_raises(script, monkeypatch):
    script.dois = {_doi(1), _doi(2)}
    monkeypatch.setattr(script, "fetch_crossref_for_api", _raise)

    assert _run(script) == 1


def test_exit_code_is_nonzero_when_nothing_can_be_checked(script, monkeypatch):
    script.dois = {_doi(1), _doi(2)}
    monkeypatch.setattr(script, "fetch_altmetric_score", _unanswered)
    monkeypatch.setattr(script, "fetch_google_scholar_citations", _no_answer)

    assert _run(script) == 1


def test_exit_code_is_zero_when_some_lookups_work(script, monkeypatch):
    script.dois = {_doi(1), _doi(2)}
    real = script.fetch_crossref_for_api
    monkeypatch.setattr(
        script,
        "fetch_crossref_for_api",
        lambda doi, **k: _raise() if doi == _doi(1) else real(doi, **k),
    )

    assert _run(script) == 0


def test_exit_code_is_zero_for_a_rejected_doi(script, monkeypatch):
    script.dois = {_doi(1)}
    rejected = "author_not_allowed"
    monkeypatch.setattr(
        script,
        "fetch_altmetric_score",
        lambda doi, **_k: sc.AltmetricResult(
            doi=doi, score=None, found=False, last_fetched_result=rejected
        ),
    )
    monkeypatch.setattr(
        script,
        "fetch_google_scholar_citations",
        lambda doi, **_k: sc.ScholarCitationsResult(
            doi=doi, citations=None, found=False, last_fetched_result=rejected
        ),
    )

    assert _run(script) == 0


def test_legacy_named_cache_file_is_still_revalidated(script):
    doi = "10.1002/(sici)1099-0844"
    path = Path(sc.CACHE_DIR) / "scholar_10.1002_(sici)1099-0844.json"
    canonical = _put(doi, "scholar", 8)
    canonical.rename(path)
    assert path != canonical
    script.dois = {doi}

    _run(script)
    assert script.calls["scholar"] == [doi]

    # The refreshed entry counts, not the leftover file
    _run(script)
    assert script.calls["scholar"] == []


def test_one_doi_that_always_fails_does_not_starve_stale_ones(script, monkeypatch):
    script.dois = {_doi(1), _doi(2)}
    _put(_doi(1), "scholar", 1, warning=BLOCKED)
    _put(_doi(2), "scholar", 8)
    real = script.fetch_google_scholar_citations

    def scholar(doi, **kwargs):
        script.blocked = doi == _doi(1)
        return real(doi, **kwargs)

    monkeypatch.setattr(script, "fetch_google_scholar_citations", scholar)

    _run(script)

    assert script.calls["scholar"] == [_doi(1), _doi(2)]


def test_excluded_dois_are_not_looked_up_again(script, tmp_path):
    """An API request can recreate the cache of a DOI that was removed."""
    add_exclusions(str(tmp_path / "data"), {"10.1/missing", "10.1/warned", "10.1/stale"})
    script.dois = {"10.1/missing", "10.1/kept"}
    _put("10.1/warned", "scholar", 1, warning=BLOCKED)
    _put("10.1/stale", "scholar", 30, citations=1)

    assert script.main() == 0

    assert script.calls["scholar"] == ["10.1/kept"]
    assert script.calls["altmetric"] == ["10.1/kept"]
