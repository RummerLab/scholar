"""A transient Altmetric failure must not replace cached successful data."""

import importlib
import io
import json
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
TRACKED_PAGE = '<link rel="canonical" href="https://www.altmetric.com/details/1">' + PAGE
EMBED = '_altmetric.embed_callback({"score": 9, "cited_by_msm_count": 3});'
OLD_COUNTS = {
    "score": 5,
    "cited_by_posts_count": 11,
    "cited_by_accounts_count": 10,
    "cited_by_msm_count": 2,
    "cited_by_bluesky_count": 4,
    "cited_by_tweeters_count": 6,
    "cited_by_peer_review_sites_count": 1,
    "mendeley_readers": 40,
}
OLD_TRACKED = {
    "found": True,
    "score": 5,
    "details": {"doi": DOI, "title": "Old", "journal": "Old journal", **OLD_COUNTS},
}


@pytest.fixture(autouse=True)
def _cache_dir(monkeypatch, tmp_path):
    monkeypatch.setattr(sc, "CACHE_DIR", str(tmp_path))
    _embed_replies(monkeypatch, (503, ""))  # never let a test reach the real endpoint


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


def _cached_session(*replies) -> requests_cache.CachedSession:
    session = requests_cache.CachedSession(backend="memory", allowable_codes=(200, 301))
    session.mount("https://", _Adapter(*replies))
    return session


def _altmetric_replies(monkeypatch, *replies) -> None:
    monkeypatch.setattr(am, "_altmetric_session", _cached_session(*replies))
    monkeypatch.setattr(am, "get_request_proxy_chain", lambda: [None])


def _embed_replies(monkeypatch, *replies) -> None:
    monkeypatch.setattr(am, "_altmetric_embed_session", _cached_session(*replies))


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


EMBED_FAILURES = [
    (403, ""),
    (404, ""),
    (503, ""),
    requests.Timeout("slow"),
    (200, "<html>blocked</html>"),
    (200, "_altmetric.embed_callback(null);"),
    (200, "_altmetric.embed_callback([1]);"),
    (301, ""),
    (200, '_altmetric.embed_callback({"error": "x"});'),
    (200, "_altmetric.embed_callback({});"),
]


@pytest.mark.parametrize("reply", EMBED_FAILURES)
def test_failed_embed_keeps_previous_counts_and_score(monkeypatch, reply):
    _seed(OLD_TRACKED, expired=True)
    previous = _entry()["last_successful_fetch"]
    _allowed_author(monkeypatch)
    _altmetric_replies(monkeypatch, (200, TRACKED_PAGE))
    _embed_replies(monkeypatch, reply)

    result = sc.fetch_altmetric_score(DOI)

    assert result.score == 5
    assert {key: result.details[key] for key in OLD_COUNTS} == OLD_COUNTS
    # The page was read, so its values replace the old ones.
    assert (result.details["title"], result.details["journal"]) == ("New title", None)
    assert result.last_fetched_result == sc.FETCH_RESULT_ERROR
    assert result.last_successful_fetch == previous
    assert _entry()["details"] == result.details
    assert _entry()["score"] == 5
    assert _entry()["warning"]
    assert _ttl() <= timedelta(hours=12)


def test_failed_embed_keeps_a_score_cached_without_details(monkeypatch):
    _seed({"found": True, "score": 5, "details": None}, expired=True)
    _allowed_author(monkeypatch)
    _altmetric_replies(monkeypatch, (200, TRACKED_PAGE))

    result = sc.fetch_altmetric_score(DOI)

    assert (result.score, result.details["score"], _entry()["score"]) == (5, 5, 5)


def test_values_on_the_page_win_over_old_ones_when_the_embed_fails(monkeypatch):
    _seed(OLD_TRACKED, expired=True)
    _allowed_author(monkeypatch)
    panel = (
        '<div class="score-panel"><img src="https://badges.altmetric.com/?score=7">'
        '<dl class="mention-counts"><dt>Bluesky</dt><dd><strong>8</strong></dd></dl></div>'
    )
    _altmetric_replies(monkeypatch, (200, TRACKED_PAGE + panel))

    result = sc.fetch_altmetric_score(DOI)

    assert (result.score, result.details["score"], _entry()["score"]) == (7, 7, 7)
    assert result.details["cited_by_bluesky_count"] == 8
    assert result.details["cited_by_msm_count"] == 2


def test_counts_survive_repeated_embed_failures(monkeypatch):
    _seed(OLD_TRACKED, expired=True)
    _allowed_author(monkeypatch)
    _altmetric_replies(monkeypatch, (200, TRACKED_PAGE))

    sc.fetch_altmetric_score(DOI, force_refresh=True)
    result = sc.fetch_altmetric_score(DOI, force_refresh=True)

    assert {key: result.details[key] for key in OLD_COUNTS} == OLD_COUNTS


def test_failed_embed_without_previous_data_returns_the_page(monkeypatch):
    _allowed_author(monkeypatch)
    _altmetric_replies(monkeypatch, (200, TRACKED_PAGE))

    result = sc.fetch_altmetric_score(DOI)

    assert (result.found, result.score, result.details["title"]) == (True, None, "New title")
    assert result.last_fetched_result == sc.FETCH_RESULT_ERROR
    assert result.last_successful_fetch is None
    assert "last_successful_fetch" not in _entry()
    assert _entry()["warning"]


def test_successful_embed_does_not_fill_in_old_counts(monkeypatch):
    _seed(OLD_TRACKED, expired=True)
    _allowed_author(monkeypatch)
    _altmetric_replies(monkeypatch, (200, TRACKED_PAGE))
    _embed_replies(monkeypatch, (200, EMBED))

    result = sc.fetch_altmetric_score(DOI)

    assert (result.score, result.details["cited_by_msm_count"]) == (9, 3)
    assert result.details["cited_by_posts_count"] is None
    assert result.last_fetched_result == sc.FETCH_RESULT_SUCCESS
    assert "warning" not in _entry()


def test_page_without_altmetric_id_is_not_an_embed_failure(monkeypatch):
    _seed(OLD_TRACKED, expired=True)
    _allowed_author(monkeypatch)
    _altmetric_replies(monkeypatch, (200, PAGE))

    result = sc.fetch_altmetric_score(DOI)

    assert result.last_fetched_result == sc.FETCH_RESULT_SUCCESS
    assert result.details["cited_by_msm_count"] is None
    assert "warning" not in _entry()
    assert _ttl() > timedelta(days=13)


@pytest.mark.parametrize("embed", [(200, EMBED), (503, "")])
def test_embed_outcome_does_not_change_the_response_fields(monkeypatch, embed):
    _allowed_author(monkeypatch)
    _altmetric_replies(monkeypatch, (200, TRACKED_PAGE))
    _embed_replies(monkeypatch, embed)

    result = sc.fetch_altmetric_score(DOI)

    assert set(result.details) == {
        "doi",
        "title",
        "journal",
        "published_text",
        "year",
        "authors",
        "url",
        "altmetric_id",
        *OLD_COUNTS,
    }
    assert _entry()["details"] == result.details


@pytest.mark.parametrize(
    "body",
    [
        "<html>blocked</html>",
        "_altmetric.embed_callback(null);",
        '_altmetric.embed_callback({"error": "x"});',
    ],
)
def test_unusable_embed_is_not_replayed_from_the_http_cache(monkeypatch, body):
    _altmetric_replies(monkeypatch, (200, TRACKED_PAGE))
    _embed_replies(monkeypatch, (200, body), (200, EMBED))

    assert am.fetch_altmetric_details(DOI).cited_by_msm_count is None
    assert am.fetch_altmetric_details(DOI).cited_by_msm_count == 3


@pytest.mark.parametrize(
    "body",
    ['{"score": 0}', '{"cited_by_posts_count": 0}', '{"readers": {"mendeley": "12"}}'],
)
def test_embed_with_only_some_metrics_is_a_success(monkeypatch, body):
    _seed(OLD_TRACKED, expired=True)
    _allowed_author(monkeypatch)
    _altmetric_replies(monkeypatch, (200, TRACKED_PAGE))
    _embed_replies(monkeypatch, (200, body))

    result = sc.fetch_altmetric_score(DOI)

    assert result.last_fetched_result == sc.FETCH_RESULT_SUCCESS
    assert result.details["cited_by_msm_count"] is None
    assert "warning" not in _entry()


REDIRECT = (301, "", "https://www.altmetric.com/details/1")
OLD_PAGE = TRACKED_PAGE.replace("New title", "Old title")
OLD_EMBED = EMBED.replace("9", "5")


def _expire() -> None:
    """Age the metrics entry so the next unforced lookup retries it."""
    path = sc._doi_metrics_cache_file(DOI, "altmetric")
    entry = {**_entry(), "expires_at": datetime.now().isoformat()}
    path.write_text(json.dumps(entry), encoding="utf-8")


def _prime_http_cache(monkeypatch, *after) -> None:
    """Fill both HTTP caches through a redirect, then queue the later page replies."""
    _allowed_author(monkeypatch)
    _altmetric_replies(monkeypatch, REDIRECT, (200, OLD_PAGE), *after)
    _embed_replies(monkeypatch, (200, OLD_EMBED), (200, EMBED))
    assert sc.fetch_altmetric_score(DOI).score == 5


def _assert_kept_then_refetched(monkeypatch) -> None:
    failed = sc.fetch_altmetric_score(DOI, force_refresh=True)
    assert (failed.score, failed.details["title"]) == (5, "Old title")
    assert failed.last_fetched_result == sc.FETCH_RESULT_ERROR
    _expire()

    result = sc.fetch_altmetric_score(DOI)

    assert (result.score, result.details["title"]) == (9, "New title")
    assert result.last_fetched_result == sc.FETCH_RESULT_SUCCESS
    assert "warning" not in _entry()


@pytest.mark.parametrize(
    "failure",
    [
        [(403, CHALLENGE)],
        [(503, "")],
        [requests.Timeout("slow")],
        [REDIRECT, (503, "")],
        [REDIRECT, requests.ConnectionError("reset")],
        [REDIRECT, (200, CHALLENGE)],
    ],
)
def test_retry_after_failed_forced_refresh_refetches_the_page(monkeypatch, failure):
    _prime_http_cache(monkeypatch, *failure, REDIRECT, (200, TRACKED_PAGE))

    _assert_kept_then_refetched(monkeypatch)


@pytest.mark.parametrize("failure", [(503, ""), requests.Timeout("slow")])
def test_retry_after_failed_forced_refresh_refetches_the_embed(monkeypatch, failure):
    _prime_http_cache(monkeypatch, REDIRECT, (200, OLD_PAGE), REDIRECT, (200, TRACKED_PAGE))
    _embed_replies(monkeypatch, (200, OLD_EMBED), failure, (200, EMBED))
    am.fetch_altmetric_details(DOI)  # the replacement session needs priming too

    _assert_kept_then_refetched(monkeypatch)


def test_forced_refresh_failing_at_crossref_also_refetches(monkeypatch):
    _prime_http_cache(monkeypatch, REDIRECT, (200, TRACKED_PAGE))

    def unavailable(*_a, **_k):
        raise sc.CrossrefUnavailableError("down")

    monkeypatch.setattr(sc, "get_crossref_metadata_cached", unavailable)
    failed = sc.fetch_altmetric_score(DOI, force_refresh=True)
    assert (failed.score, failed.details["title"]) == (5, "Old title")
    assert failed.last_fetched_result == sc.FETCH_RESULT_ERROR
    _expire()
    _allowed_author(monkeypatch)

    result = sc.fetch_altmetric_score(DOI)

    assert (result.score, result.details["title"]) == (9, "New title")


def test_refetch_survives_further_failures(monkeypatch):
    _prime_http_cache(monkeypatch, (503, ""), (503, ""), REDIRECT, (200, TRACKED_PAGE))
    sc.fetch_altmetric_score(DOI, force_refresh=True)
    _expire()

    def unavailable(*_a, **_k):
        raise sc.CrossrefUnavailableError("down")

    monkeypatch.setattr(sc, "get_crossref_metadata_cached", unavailable)
    sc.fetch_altmetric_score(DOI)
    _expire()
    _allowed_author(monkeypatch)
    sc.fetch_altmetric_score(DOI)  # the second 503
    _expire()

    assert sc.fetch_altmetric_score(DOI).details["title"] == "New title"


class _ProxySession:
    """Answer each proxy with the next status, or raise the next exception."""

    def __init__(self, monkeypatch, *replies):
        self.replies = replies
        self.used: list[str] = []
        chain = [{"https": f"proxy{i}"} for i in range(len(replies))]
        monkeypatch.setattr(am, "get_request_proxy_chain", lambda: chain)

    def get(self, _url, *, proxies, **_kwargs):
        reply = self.replies[len(self.used)]
        self.used.append(proxies["https"])
        if isinstance(reply, Exception):
            raise reply
        response = requests.Response()
        response.status_code = reply
        return response

    def fetch(self) -> int:
        return am._get_with_proxy_retries(self, "https://example.invalid", headers={}).status_code


@pytest.mark.parametrize("blocked", [403, 429, 500, 503])
def test_blocked_response_tries_the_next_proxy(monkeypatch, blocked):
    session = _ProxySession(monkeypatch, blocked, 200, 200)

    assert session.fetch() == 200
    assert session.used == ["proxy0", "proxy1"]


@pytest.mark.parametrize("status", [200, 404, 410])
def test_answer_from_altmetric_is_returned_at_once(monkeypatch, status):
    session = _ProxySession(monkeypatch, status, 200)

    assert session.fetch() == status
    assert session.used == ["proxy0"]


@pytest.mark.parametrize(
    "replies",
    [(403, 429), (429, requests.Timeout("slow")), (requests.Timeout("slow"), 429)],
)
def test_all_proxies_blocked_returns_the_last_response(monkeypatch, replies):
    session = _ProxySession(monkeypatch, *replies)

    assert session.fetch() == 429
    assert len(session.used) == 2


def test_all_proxies_failing_raises(monkeypatch):
    session = _ProxySession(monkeypatch, requests.Timeout("a"), requests.ConnectionError("b"))

    with pytest.raises(requests.ConnectionError):
        session.fetch()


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
