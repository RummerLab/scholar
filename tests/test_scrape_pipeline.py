"""Offline multi-run tests for the scrape pipeline (main.py), with a fake ``scholarly``."""

import copy
import importlib
import json
import os
import signal
import sys
import time
from datetime import datetime, timedelta
from pathlib import Path

import pytest
import requests
from scholarly import _navigator as scholarly_navigator

import main
from src import crossref_details, doi_resolver, journal_impact_factor, scholar_fetcher, serve
from src import doi as doi_module
from src.config import Config
from src.doi_resolver import resolve_doi_for_publication
from src.excluded_dois import EXCLUDED_FILENAME, add_exclusions, load_exclusions

SCHOLAR_ID = "ynWS968AAAAJ"


class Kill(BaseException):
    """Stands in for the process being killed."""


class FakeScholarly:
    """A profile whose listing, coauthors and failures can change between runs."""

    def __init__(self):
        self.listing = [("A", 10), ("B", 5), ("C", 1)]
        self.coauthors = ["co1", "co2"]
        self.fail = set()
        self.calls = []
        self.on_fill = lambda key: None

    def search_author_id(self, scholar_id):
        return {"scholar_id": scholar_id, "name": "Jodie L Rummer", "container_type": "Author"}

    def fill(self, obj, sections=None):
        if obj.get("scholar_id") == SCHOLAR_ID:
            if "profile" in self.fail:
                raise RuntimeError("blocked")
            obj["citedby"] = 100
            obj["publications"] = [
                {"author_pub_id": key, "bib": {"title": f"Paper {key}"}, "num_citations": cites}
                for key, cites in self.listing
            ]
            obj["coauthors"] = [{"scholar_id": c, "name": c} for c in self.coauthors]
            return obj
        key = obj.get("author_pub_id") or obj["scholar_id"]
        self.calls.append(key)
        obj["filled"] = True  # scholarly mutates in place, even when the fill then fails
        self.on_fill(key)
        if key in self.fail:
            raise RuntimeError(f"blocked {key}")
        if "author_pub_id" in obj:
            obj["bib"].update(journal="Journal J", author="Jodie L Rummer")
            obj["pub_url"] = f"https://example.test/{key}"
        else:
            obj["hindex"] = 7
        return obj


class Pipeline:
    def __init__(self, data_dir, fake):
        self.data_dir = data_dir
        self.fake = fake
        self.path = data_dir / f"{SCHOLAR_ID}.json"
        self.checkpoint = data_dir / f"{SCHOLAR_ID}.checkpoint"
        self.doi_lookups = []
        self.factors = {"journal j": "5"}
        self.appended = []

    def run(self, **overrides):
        settings = {
            "scholar_data_dir": str(self.data_dir),
            "fresh_data_seconds": -1,
            "coauthor_delay_seconds": 0,
            "publication_delay_seconds": 0,
            "scrape_timeout_seconds": 0,
        }
        self.fake.calls.clear()
        return main.run(SCHOLAR_ID, Config(scholar_id=SCHOLAR_ID, **(settings | overrides)))

    def load(self):
        return json.loads(self.path.read_text())

    def write(self, data):
        self.path.write_text(json.dumps(data))

    def pubs(self):
        return {p["author_pub_id"]: p for p in self.load()["publications"]}

    def summary(self):
        return [
            (p["author_pub_id"], p["num_citations"], p.get("doi"))
            for p in self.load()["publications"]
        ]


@pytest.fixture
def pipeline(tmp_path, monkeypatch):
    fake = FakeScholarly()
    p = Pipeline(tmp_path, fake)

    def resolve(pub_url, title, author, **previous):
        if previous.get("previous_doi"):
            return {key.removeprefix("previous_"): value for key, value in previous.items()}
        key = pub_url.rsplit("/", 1)[1]
        p.doi_lookups.append(key)
        return {"doi": f"10.1234/{key}", "doi_link": f"https://doi.org/10.1234/{key}"}

    monkeypatch.setattr(scholar_fetcher, "scholarly", fake)
    monkeypatch.setattr(main, "resolve_doi_for_publication", resolve)
    monkeypatch.setattr(journal_impact_factor, "load_impact_factor", lambda: dict(p.factors))
    monkeypatch.setattr(
        journal_impact_factor, "add_impact_factor", lambda name, value: p.appended.append(name)
    )
    monkeypatch.setattr(time, "sleep", lambda seconds: None)
    return p


def test_later_runs_follow_the_listing(pipeline):
    assert pipeline.run() == 0
    pipeline.doi_lookups.clear()
    pipeline.fake.listing = [("B", 50), ("A", 11), ("NEW", 2)]  # reorder, insert, remove C

    assert pipeline.run() == 0

    assert pipeline.summary() == [
        ("B", 50, "10.1234/B"),
        ("A", 11, "10.1234/A"),
        ("NEW", 2, "10.1234/NEW"),
    ]
    assert pipeline.doi_lookups == ["NEW"]
    assert not pipeline.checkpoint.exists()


def test_old_production_file_is_refreshed_on_the_first_run(pipeline):
    """Early-2025 shape: no schema_version or last_fetched, saved indexes, duplicates."""

    def old(key, cites, doi, factor="3.1", with_id=True):
        record = {
            "bib": {"title": f"Paper {key}", "journal": "Journal J", "impact_factor": factor},
            "num_citations": cites,
            "doi": doi,
            "doi_link": "",
            "filled": True,
        }
        return record | ({"author_pub_id": key} if with_id else {})

    pipeline.write(
        {
            "name": "Jodie L Rummer",
            "news": [{"title": "old"}],
            "_last_successful_publication_index": 99,
            "_last_successful_coauthor_index": 99,
            "coauthors": [{"scholar_id": "co1", "name": "co1", "hindex": 1}],
            "publications": [
                old("B", 1, "10.1234/old-B"),
                old("A", 1, "10.1234/old-A", with_id=False),
                old("C", 1, "", factor=None),
                old("C", 1, "10.1234/old-C"),
            ],
        }
    )
    pipeline.fake.listing = [("A", 10), ("B", 5), ("C", 1), ("NEW", 0)]

    assert pipeline.run() == 0

    assert pipeline.summary() == [
        ("A", 10, "10.1234/old-A"),
        ("B", 5, "10.1234/old-B"),
        ("C", 1, "10.1234/old-C"),
        ("NEW", 0, "10.1234/NEW"),
    ]
    data = pipeline.load()
    assert data["last_fetched"] and data["schema_version"] == 1
    assert not [key for key in data if key.startswith("_")]
    assert [c["hindex"] for c in data["coauthors"]] == [7, 7]
    assert pipeline.doi_lookups == ["NEW"]


def test_served_file_is_untouched_until_the_run_completes(pipeline):
    assert pipeline.run() == 0
    before = pipeline.path.read_text()
    seen = []

    def check(key):
        seen.append(pipeline.path.read_text() == before)
        assert [f for f in os.listdir(pipeline.data_dir) if f.endswith(".json")] == [
            pipeline.path.name
        ]

    pipeline.fake.on_fill = check
    pipeline.fake.listing = [("A", 99), ("B", 5), ("C", 1)]
    assert pipeline.run() == 0
    assert seen and all(seen)
    assert pipeline.pubs()["A"]["num_citations"] == 99


def test_first_run_writes_nothing_served_until_complete(pipeline):
    pipeline.fake.on_fill = lambda key: (_ for _ in ()).throw(Kill()) if key == "B" else None
    with pytest.raises(Kill):
        pipeline.run()
    assert not pipeline.path.exists()
    assert pipeline.checkpoint.exists()


def test_killed_run_resumes_without_redoing_finished_work(pipeline):
    assert pipeline.run() == 0
    before = pipeline.load()

    def kill_at_c(key):
        if key == "C":
            raise Kill

    pipeline.fake.on_fill = kill_at_c
    pipeline.fake.listing = [("A", 20), ("B", 6), ("C", 2)]
    with pytest.raises(Kill):
        pipeline.run()
    assert pipeline.load() == before

    pipeline.fake.on_fill = lambda key: None
    pipeline.fake.listing = [("C", 3), ("A", 21), ("B", 7)]
    assert pipeline.run() == 0

    assert "A" not in pipeline.fake.calls and "B" not in pipeline.fake.calls
    assert pipeline.summary() == [
        ("C", 3, "10.1234/C"),
        ("A", 21, "10.1234/A"),
        ("B", 7, "10.1234/B"),
    ]
    assert pipeline.load()["last_fetched"] > before["last_fetched"]
    assert not pipeline.checkpoint.exists()


def test_kill_during_a_checkpoint_write_keeps_the_previous_checkpoint(pipeline, monkeypatch):
    real_replace = os.replace
    writes = []

    def die_on_second(src, dst):
        writes.append(dst)
        if len(writes) == 2:
            raise Kill
        real_replace(src, dst)

    monkeypatch.setattr(os, "replace", die_on_second)
    with pytest.raises(Kill):
        pipeline.run()
    assert os.listdir(pipeline.data_dir) == [pipeline.checkpoint.name]

    monkeypatch.setattr(os, "replace", real_replace)
    assert pipeline.run() == 0
    assert "A" not in pipeline.fake.calls and "B" in pipeline.fake.calls


@pytest.mark.parametrize(
    "content",
    [
        "{truncated",
        "[]",
        json.dumps({"created_at": "2099-01-01", "publications": [], "coauthors": {}}),
    ],
)
def test_unusable_checkpoint_is_ignored(pipeline, content):
    pipeline.checkpoint.write_text(content)
    assert pipeline.run() == 0
    assert pipeline.fake.calls.count("A") == 1


@pytest.mark.parametrize("age", ["published", "expired"])
def test_stale_checkpoint_is_not_reused(pipeline, age):
    assert pipeline.run() == 0
    now = datetime.now()
    stamp = (now - timedelta(days=30)).isoformat()
    record = {"author_pub_id": "A", "bib": {"title": "stale"}, "doi": "10.1234/stale"}
    pipeline.checkpoint.write_text(
        json.dumps(
            {
                # "published": left by a run killed between publishing and deleting it.
                "created_at": stamp if age == "published" else now.isoformat(),
                "publications": {
                    "A": {"at": now.isoformat() if age == "published" else stamp, "record": record}
                },
                "coauthors": {},
            }
        )
    )
    assert pipeline.run() == 0
    assert "A" in pipeline.fake.calls
    assert pipeline.pubs()["A"]["doi"] == "10.1234/A"


def test_failed_fill_keeps_the_previous_record_and_is_retried(pipeline):
    assert pipeline.run() == 0
    previous = pipeline.pubs()["A"]
    pipeline.fake.fail = {"A"}
    pipeline.fake.listing = [("A", 30), ("B", 5), ("C", 1)]

    assert pipeline.run() == 0
    assert pipeline.pubs()["A"] == previous | {"num_citations": 30}

    pipeline.fake.fail = set()
    assert pipeline.run() == 0
    assert "A" in pipeline.fake.calls


def test_first_run_publishes_a_failed_fill_as_only_the_listing_entry(pipeline):
    pipeline.fake.fail = {"A"}
    assert pipeline.run() == 0
    record = pipeline.pubs()["A"]
    assert record["num_citations"] == 10
    assert record["doi"] == ""
    assert "filled" not in record and "pub_url" not in record
    assert "A" not in pipeline.doi_lookups


@pytest.mark.parametrize("fail", [{"A", "B"}, {"A", "B", "C"}, {"co1", "co2"}])
def test_largely_failed_run_returns_non_zero_and_resumes(pipeline, fail):
    assert pipeline.run() == 0
    before = pipeline.load()
    pipeline.fake.fail = fail
    pipeline.fake.listing = [("A", 30), ("B", 6), ("C", 2)]

    assert pipeline.run() == 1

    after = pipeline.load()
    assert after["last_fetched"] == before["last_fetched"]
    assert [p["doi"] for p in after["publications"]] == [p["doi"] for p in before["publications"]]
    assert [p["num_citations"] for p in after["publications"]] == [30, 6, 2]
    assert after["coauthors"] == before["coauthors"]
    assert pipeline.checkpoint.exists()

    pipeline.fake.fail = set()
    assert pipeline.run() == 0
    assert set(pipeline.fake.calls) == fail
    assert pipeline.load()["last_fetched"] > before["last_fetched"]


def test_largely_failed_first_run_publishes_nothing(pipeline):
    pipeline.fake.fail = {"A", "B", "C"}
    assert pipeline.run() == 1
    assert not pipeline.path.exists()


def test_failed_profile_fetch_changes_nothing(pipeline):
    assert pipeline.run() == 0
    before = pipeline.path.read_text()
    pipeline.fake.fail = {"profile"}
    assert pipeline.run() == 1
    assert pipeline.path.read_text() == before


@pytest.mark.parametrize("kept", [0, 5])
def test_empty_or_drastically_shorter_listing_is_rejected(pipeline, kept):
    listing = [(f"P{i}", i) for i in range(10)]
    pipeline.fake.listing = listing
    assert pipeline.run() == 0
    before = pipeline.path.read_text()
    pipeline.fake.listing = listing[:kept]

    assert pipeline.run() == 1
    assert pipeline.path.read_text() == before

    assert pipeline.run(allow_publication_shrink=True) == 0
    assert len(pipeline.load()["publications"]) == kept


def test_shortened_coauthor_list_keeps_the_previous_one(pipeline):
    pipeline.fake.coauthors = [f"co{i}" for i in range(30)]
    assert pipeline.run() == 0
    before = pipeline.load()["coauthors"]
    pipeline.fake.coauthors = [f"co{i}" for i in range(20)]  # scholarly's "top 20" fallback
    assert pipeline.run() == 0
    assert pipeline.load()["coauthors"] == before


def test_duplicate_listing_rows_are_published_once(pipeline):
    pipeline.fake.listing = [("A", 10), ("B", 5), ("A", 10)]
    assert pipeline.run() == 0
    assert [row[0] for row in pipeline.summary()] == ["A", "B"]


def test_publications_are_fetched_before_coauthors(pipeline):
    pipeline.run()
    assert pipeline.fake.calls == ["A", "B", "C", "co1", "co2"]


def test_last_fetched_is_the_start_of_the_run(pipeline):
    """So a long run does not make the next day's run look unnecessary."""
    started = []
    pipeline.fake.on_fill = lambda key: started.append(datetime.now().isoformat())
    assert pipeline.run() == 0
    assert pipeline.load()["last_fetched"] <= started[0]
    assert pipeline.run(fresh_data_seconds=3600) == 0
    assert pipeline.fake.calls == []


def test_record_that_cannot_be_processed_does_not_crash_the_run(pipeline, monkeypatch):
    def standardise(authors):
        if not standardise.calls:
            standardise.calls.append(1)
            raise IndexError("odd author string")
        return authors

    standardise.calls = []
    monkeypatch.setattr(crossref_details, "standardise_authors", standardise)
    assert pipeline.run() == 0
    assert len(pipeline.load()["publications"]) == 3


def test_unreadable_sheet_keeps_stored_impact_factors(pipeline, monkeypatch):
    assert pipeline.run() == 0

    for broken in (lambda: {}, lambda: (_ for _ in ()).throw(RuntimeError("APIError 429"))):
        monkeypatch.setattr(journal_impact_factor, "load_impact_factor", broken)
        assert pipeline.run() == 0
        assert [p["bib"]["impact_factor"] for p in pipeline.load()["publications"]] == ["5"] * 3
    assert pipeline.appended == []


def test_unknown_journal_is_added_once(pipeline):
    pipeline.factors = {"something else": "1"}
    assert pipeline.run() == 0
    assert pipeline.appended == ["journal j"]
    assert pipeline.pubs()["A"]["bib"]["impact_factor"] == ""


def test_input_listing_is_not_mutated_by_a_failed_fill(pipeline):
    entry = {"author_pub_id": "A", "bib": {"title": "Paper A"}}
    original = copy.deepcopy(entry)
    pipeline.fake.fail = {"A"}
    with pytest.raises(RuntimeError):
        scholar_fetcher.fill_publication(entry)
    assert entry == original


def test_time_limit_stops_the_run_and_the_next_one_continues(pipeline):
    assert pipeline.run() == 0
    before = pipeline.path.read_text()

    def alarm_at_b(key):
        if key == "B":
            signal.raise_signal(signal.SIGALRM)

    pipeline.fake.on_fill = alarm_at_b
    assert pipeline.run(scrape_timeout_seconds=1000) == 1
    assert pipeline.path.read_text() == before
    assert pipeline.checkpoint.exists()
    assert pipeline.fake.calls == ["A", "B"]  # not retried, not treated as a failed fill
    assert signal.getitimer(signal.ITIMER_REAL) == (0.0, 0.0)

    pipeline.fake.on_fill = lambda key: None
    assert pipeline.run(scrape_timeout_seconds=1000) == 0
    assert "A" not in pipeline.fake.calls
    assert signal.getitimer(signal.ITIMER_REAL) == (0.0, 0.0)


def test_time_limit_interrupts_scholarly_retrying_a_block_forever(pipeline, monkeypatch, caplog):
    """The real Navigator loops without counting tries on 403 when there is no proxy."""

    class Blocked:
        status_code = 403
        text = ""

        def get(self, *args, **kwargs):
            return self

    navigator = scholarly_navigator.Navigator()
    monkeypatch.setattr(navigator, "_session1", Blocked())
    monkeypatch.setattr(navigator, "_session2", Blocked())
    monkeypatch.setattr(navigator, "_new_session", lambda **kwargs: None)
    monkeypatch.setattr(navigator.pm1, "has_proxy", lambda: False)
    monkeypatch.setattr(navigator.pm2, "has_proxy", lambda: False)
    monkeypatch.setattr(
        pipeline.fake,
        "search_author_id",
        lambda scholar_id: navigator._get_page("/citations?user=x"),
    )

    assert pipeline.run(scrape_timeout_seconds=0.2) == 1
    assert "Stopped after" in caplog.text
    assert not pipeline.path.exists()


def test_time_limit_is_read_from_the_environment(monkeypatch):
    monkeypatch.delenv("SCRAPE_TIMEOUT_SECONDS", raising=False)
    assert Config(scholar_id=SCHOLAR_ID).scrape_timeout_seconds == 4 * 60 * 60
    monkeypatch.setenv("SCRAPE_TIMEOUT_SECONDS", "90")
    assert Config(scholar_id=SCHOLAR_ID).scrape_timeout_seconds == 90


def test_first_run_creates_the_data_directory(pipeline, tmp_path):
    data_dir = tmp_path / "not" / "there"
    assert pipeline.run(scholar_data_dir=str(data_dir)) == 0
    assert os.listdir(data_dir) == [pipeline.path.name]


class FakeDoiOrg:
    """The real resolver, with every network call replaced and counted."""

    def __init__(self, monkeypatch):
        self.requests = []
        self.searches = []
        self.unregistered = set()
        monkeypatch.setattr(main, "resolve_doi_for_publication", resolve_doi_for_publication)
        monkeypatch.setattr(doi_module, "_fetch_json", self.fetch_json)
        monkeypatch.setattr(doi_resolver, "_get_doi_impl", lambda url, author: None)
        monkeypatch.setattr(doi_resolver, "_get_doi_from_title_impl", self.search)

    def fetch_json(self, url):
        self.requests.append(url)
        if url.startswith("https://shortdoi.org/"):
            return {"ShortDOI": "10/short"}
        doi = url.removeprefix("https://doi.org/api/handles/")
        if doi in self.unregistered:
            response = requests.Response()
            response.status_code = 404
            raise requests.HTTPError(response=response)
        return {"values": [{"type": "URL", "data": {"value": f"https://example.test/{doi}"}}]}

    def search(self, title, author):
        self.searches.append(title)


def stored_record(key, doi, **fields):
    return {
        "author_pub_id": key,
        "bib": {"title": f"Paper {key}", "journal": "Journal J"},
        "num_citations": 0,
        "doi": doi,
        "doi_link": f"https://doi.org/{doi}",
        "doi_short": f"10/{key.lower()}",
        "doi_short_link": f"https://doi.org/10/{key.lower()}",
        "doi_resolved_link": f"https://publisher.test/{key}",
    } | fields


def doi_fields(record):
    return {key: record[key] for key in main._DOI_FIELDS}


def test_complete_stored_data_needs_no_doi_requests(pipeline, monkeypatch):
    doi_org = FakeDoiOrg(monkeypatch)
    stored = [stored_record(f"P{i}", f"10.1234/paper.{i}") for i in range(200)]
    pipeline.write({"publications": stored})
    pipeline.fake.listing = [(f"P{i}", i) for i in reversed(range(200))]

    assert pipeline.run() == 0

    assert doi_org.requests == [] and doi_org.searches == []
    published = pipeline.pubs()
    assert all(doi_fields(published[p["author_pub_id"]]) == doi_fields(p) for p in stored)


def test_stored_doi_with_publisher_addition_is_corrected(pipeline, monkeypatch):
    doi_org = FakeDoiOrg(monkeypatch)
    doi_org.unregistered = {"10.1234/a/full"}
    pipeline.write({"publications": [stored_record("A", "10.1234/a/full")]})
    pipeline.fake.listing = [("A", 1)]

    assert pipeline.run() == 0

    record = pipeline.pubs()["A"]
    assert record["doi"] == "10.1234/a"
    assert record["doi_link"] == "https://doi.org/10.1234/a"
    assert record["doi_resolved_link"] == "https://example.test/10.1234/a"


def test_blank_resolved_link_is_looked_up_again(pipeline, monkeypatch):
    FakeDoiOrg(monkeypatch)
    pipeline.write({"publications": [stored_record("A", "10.1234/a", doi_resolved_link="")]})
    pipeline.fake.listing = [("A", 1)]

    assert pipeline.run() == 0

    record = pipeline.pubs()["A"]
    assert record["doi_resolved_link"] == "https://example.test/10.1234/a"
    assert record["doi_short"] == "10/a"


def test_resolver_error_keeps_the_stored_doi(pipeline, monkeypatch):
    def broken(*args, **kwargs):
        raise RuntimeError("resolver broke")

    stored = stored_record("A", "10.1234/a", doi_resolved_link="")
    pipeline.write({"publications": [stored]})
    pipeline.fake.listing = [("A", 1)]
    monkeypatch.setattr(main, "resolve_doi_for_publication", broken)

    assert pipeline.run() == 0
    assert doi_fields(pipeline.pubs()["A"]) == doi_fields(stored)


@pytest.mark.parametrize("interruption", ["killed", "largely failed"])
def test_finished_publications_without_a_doi_are_not_searched_again(
    pipeline, monkeypatch, interruption
):
    doi_org = FakeDoiOrg(monkeypatch)

    def interrupt(key):
        if interruption == "killed" and key == "B":
            raise Kill

    pipeline.fake.on_fill = interrupt
    if interruption == "killed":
        with pytest.raises(Kill):
            pipeline.run()
    else:
        pipeline.fake.fail = {"B", "C"}
        assert pipeline.run() == 1
    pipeline.fake.on_fill = lambda key: None
    pipeline.fake.fail = set()

    assert pipeline.run() == 0
    assert doi_org.searches == ["Paper A", "Paper B", "Paper C"]


def _remove(pipeline, monkeypatch, *dois):
    """Run the removal script against the pipeline's data and an empty cache."""
    monkeypatch.syspath_prepend(str(Path(__file__).parent.parent / "scripts"))
    script = importlib.import_module("remove_dois_from_data_and_cache")
    monkeypatch.setattr(script, "CACHE_DIR", str(pipeline.data_dir / "cache"))
    monkeypatch.setenv("SCHOLAR_DATA_DIR", str(pipeline.data_dir))
    monkeypatch.setattr(sys, "argv", ["remove", *dois])
    assert script.main() == 0


def _published(pipeline):
    return [p["author_pub_id"] for p in pipeline.load()["publications"]]


def test_removed_doi_stays_removed_by_later_scrapes(pipeline, monkeypatch):
    assert pipeline.run() == 0
    _remove(pipeline, monkeypatch, "10.1234/a")
    assert _published(pipeline) == ["B", "C"]
    assert load_exclusions(str(pipeline.data_dir)) == {"10.1234/a", "A"}

    # Matched on the ID, so neither a failing fill nor a lost DOI brings it back
    pipeline.fake.fail = {"A"}
    assert pipeline.run() == 0
    assert _published(pipeline) == ["B", "C"]
    assert "A" not in pipeline.fake.calls


def test_excluded_doi_without_a_known_id_is_dropped_after_lookup(pipeline):
    add_exclusions(str(pipeline.data_dir), {"10.1234/a"})
    assert pipeline.run() == 0
    assert _published(pipeline) == ["B", "C"]


def test_removal_during_a_run_is_honoured(pipeline):
    data_dir = str(pipeline.data_dir)
    pipeline.fake.on_fill = lambda key: add_exclusions(data_dir, {"A"}) if key == "B" else None
    assert pipeline.run() == 0
    assert _published(pipeline) == ["B", "C"]


def test_unreadable_exclusion_list_is_not_ignored_or_replaced(tmp_path):
    (tmp_path / EXCLUDED_FILENAME).mkdir()
    with pytest.raises(OSError):
        add_exclusions(str(tmp_path), {"10.1234/a"})


def test_exclusion_list_is_not_listed_as_a_scholar(tmp_path, monkeypatch):
    add_exclusions(str(tmp_path), {"10.1234/a"})
    monkeypatch.setattr(serve, "SCHOLAR_DATA_DIR_ABS", str(tmp_path))
    assert serve.app.test_client().get("/scholars").get_json() == {"scholars": []}


def test_conference_publications_get_standardised_authors(monkeypatch):
    monkeypatch.setattr(main, "resolve_doi_for_publication", pytest.fail)
    pub = {"bib": {"journal": "Symposium on Fish", "author": "Ann McCormick and JL Rummer"}}
    enriched = main._enrich_publication(pub, "Jodie L Rummer", None)
    assert enriched["bib"]["authors_standardised"] == "McCormick, A., Rummer, J. L."


def test_coauthors_are_filled_without_their_publication_lists(monkeypatch):
    asked = []

    class Fake:
        def fill(self, obj, sections=None):
            asked.append(sections)
            return obj

    monkeypatch.setattr(scholar_fetcher, "scholarly", Fake())
    scholar_fetcher.fill_coauthor({"scholar_id": "co1"})
    assert set(asked[0]) == {"basics", "indices", "counts", "public_access"}
