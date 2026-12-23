"""An API request must finish within its budget however the upstreams hang (issue 154)."""

import io
import threading
from types import SimpleNamespace

import pytest
import requests
import requests_cache
from urllib3 import HTTPResponse

from src import altmetric as am
from src import crossref as cr
from src import scholar_citations as sc
from src import serve, time_budget

DOI = "10.1000/hung"
TITLE = "Thermal tolerance of coral reef fishes under ocean warming"
ROUTES = ["altmetric", "google-citations", "crossref"]
# Three Tor attempts and four SOCKS5 proxies
CHAIN = [{"https": f"proxy-{n}"} for n in (0, 0, 0, 1, 2, 3, 4)]
CROSSREF = {
    "status": "ok",
    "message": {"title": [TITLE], "author": [{"given": "Jodie", "family": "Rummer"}]},
}


class Clock:
    now = 0.0

    def __call__(self):
        return self.now


@pytest.fixture
def clock(monkeypatch):
    clock = Clock()
    monkeypatch.setattr(time_budget, "monotonic", clock)
    return clock


@pytest.fixture(autouse=True)
def _isolated(monkeypatch, tmp_path):
    monkeypatch.setattr(sc, "CACHE_DIR", str(tmp_path))
    monkeypatch.setattr(sc, "get_request_proxy_chain", lambda: CHAIN)
    monkeypatch.setattr(am, "get_request_proxy_chain", lambda: CHAIN)
    monkeypatch.setattr(am, "_logged_failures", set())
    monkeypatch.setattr(cr, "_logged_failures", set())


def _hang(clock, attempts):
    """A ``get`` that uses up its whole timeout and then fails."""

    def get(url, *, timeout, **_kwargs):
        attempts.append(timeout)
        clock.now += timeout
        raise requests.Timeout("hung")

    return get


def _reply(**attributes):
    return lambda url, **_kwargs: SimpleNamespace(
        ok=True, status_code=200, is_redirect=False, url=url, **attributes
    )


def _upstreams(monkeypatch, get):
    for session in (cr._crossref_session, am._altmetric_session, sc._scholar_session):
        monkeypatch.setattr(session, "get", get)


def _crossref_answers(monkeypatch):
    monkeypatch.setattr(cr._crossref_session, "get", _reply(json=lambda: CROSSREF))


def _seed_scholar(citations=57):
    sc._write_cache(
        DOI,
        "scholar",
        {"found": True, "citations": citations, "last_fetched_result": "success"},
        cache_seconds=-1,
    )


@pytest.mark.parametrize("crossref_hangs", [True, False])
@pytest.mark.parametrize("route", ROUTES)
def test_hung_upstreams_stay_within_the_budget(monkeypatch, clock, route, crossref_hangs):
    attempts = []
    _upstreams(monkeypatch, _hang(clock, attempts))
    if not crossref_hangs:
        _crossref_answers(monkeypatch)

    response = serve.app.test_client().get(f"/{route}/{DOI}")

    assert response.status_code != 500
    assert clock.now <= serve.DOI_REQUEST_BUDGET_SECONDS < 120
    assert all(timeout <= 30 for timeout in attempts)


def test_hung_tor_leaves_time_for_socks5(monkeypatch, clock):
    used = []

    def get(url, *, timeout, proxies, **_kwargs):
        used.append(proxies)
        clock.now += timeout
        raise requests.Timeout("hung")

    _crossref_answers(monkeypatch)
    monkeypatch.setattr(sc._scholar_session, "get", get)

    serve.app.test_client().get(f"/google-citations/{DOI}")

    assert CHAIN[3] in used


@pytest.mark.parametrize(
    "fetch", [sc.fetch_google_scholar_citations, sc.fetch_altmetric_score], ids=["gs", "alt"]
)
def test_without_a_budget_every_proxy_gets_the_full_timeout(monkeypatch, clock, fetch):
    attempts = []
    _crossref_answers(monkeypatch)
    monkeypatch.setattr(sc._scholar_session, "get", _hang(clock, attempts))
    monkeypatch.setattr(am._altmetric_session, "get", _hang(clock, attempts))

    fetch(DOI)

    assert attempts == [30] * len(CHAIN)


def test_timed_out_scholar_lookup_keeps_the_previous_count(monkeypatch, clock):
    _seed_scholar()
    _crossref_answers(monkeypatch)
    monkeypatch.setattr(sc._scholar_session, "get", _hang(clock, []))

    response = serve.app.test_client().get(f"/google-citations/{DOI}")

    assert response.json["citations"] == 57
    assert response.json["last_fetched_result"] == "error"
    assert "ran out of time" in response.json["warning"]
    assert response.headers["Cache-Control"].startswith("public, max-age=300")


def test_budget_ending_in_the_title_search_is_not_reported_as_not_found(monkeypatch, clock):
    _seed_scholar()
    _crossref_answers(monkeypatch)

    def get(url, **_kwargs):
        clock.now += serve.DOI_REQUEST_BUDGET_SECONDS
        return SimpleNamespace(
            ok=True, status_code=200, url=url, text="<div>did not match any articles</div>"
        )

    monkeypatch.setattr(sc._scholar_session, "get", get)

    result = sc.fetch_google_scholar_citations(
        DOI, budget=time_budget.TimeBudget(serve.DOI_REQUEST_BUDGET_SECONDS)
    )

    assert (result.citations, result.last_fetched_result) == (57, "error")


@pytest.mark.parametrize("route", ROUTES)
def test_slow_drip_is_abandoned(monkeypatch, clock, route):
    """A requests timeout restarts with every byte, so the wait itself must be bounded."""
    released = threading.Event()

    def drip(url, **_kwargs):
        released.wait()
        raise requests.ConnectionError("released")

    def wait(_done, seconds):
        clock.now += seconds
        return False

    _upstreams(monkeypatch, drip)
    monkeypatch.setattr(time_budget, "_wait", wait)
    try:
        response = serve.app.test_client().get(f"/{route}/{DOI}")
    finally:
        released.set()

    assert response.status_code != 500
    assert clock.now <= serve.DOI_REQUEST_BUDGET_SECONDS


def test_each_request_gets_its_own_budget(monkeypatch, clock):
    budgets = []

    def fetch(doi, *, budget, **_kwargs):
        budgets.append(budget)
        return sc.CrossrefResult(doi=doi, found=False)

    monkeypatch.setattr(serve, "fetch_crossref_for_api", fetch)
    client = serve.app.test_client()
    client.get(f"/crossref/{DOI}")
    client.get(f"/crossref/{DOI}")

    assert budgets[0] is not budgets[1]


class _Adapter(requests.adapters.BaseAdapter):
    """Answer at once, except for ``/hang``, which waits until released."""

    def __init__(self):
        super().__init__()
        self.sent = []
        self.released = threading.Event()

    def send(self, request, **_kwargs):
        self.sent.append(request.url)
        if request.url.endswith("/hang"):
            self.released.wait()
            raise requests.ConnectionError("released")
        response = requests.Response()
        response.status_code = 200
        response.raw = HTTPResponse(body=io.BytesIO(b"page"), status=200, preload_content=False)
        response.url = request.url
        response.request = request
        return response

    def close(self):
        pass


def test_cached_session_works_from_the_budget_thread(monkeypatch, tmp_path, clock):
    session = requests_cache.CachedSession(str(tmp_path / "http"), backend="sqlite")
    adapter = _Adapter()
    session.mount("https://", adapter)
    budget = time_budget.TimeBudget(60)

    def get(path):
        return budget.get(session, f"https://upstream.invalid/{path}", timeout=5)

    first = get("page")
    assert (first.from_cache, get("page").from_cache) == (False, True)
    am._evict_from_http_cache(session, first)
    assert get("page").from_cache is False

    with monkeypatch.context() as patch:
        patch.setattr(time_budget, "_wait", lambda _done, _seconds: False)
        with pytest.raises(requests.Timeout):
            get("hang")
    try:
        # The abandoned request must not hold up the session
        assert get("other").text == "page"
    finally:
        adapter.released.set()
