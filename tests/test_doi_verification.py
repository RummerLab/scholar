"""DOI verification: URL matching, handle API, CAPTCHA retry and parsed candidates."""

import io
import json

import pytest
import requests
import requests_cache
from requests.adapters import HTTPAdapter
from urllib3 import HTTPResponse

from src import doi

OUP = "https://academic.oup.com/conphys"
LOOKUP = f"{OUP}/article-lookup/doi/10.1093/conphys/coab030"


@pytest.fixture(autouse=True)
def isolated(monkeypatch):
    """Fresh module caches and state, and no real sleeping."""
    sleeps: list[float] = []
    monkeypatch.setattr(doi.time, "sleep", sleeps.append)
    monkeypatch.setattr(doi, "last_scraped", {})
    monkeypatch.setattr(doi, "sites_blocking_scrappers", [])
    for cached in (
        doi.check_doi_via_redirect,
        doi.get_doi_api,
        doi.get_url_content_using_requests,
        doi.get_url_content_using_scrapling,
    ):
        cached.cache_clear()
    return sleeps


@pytest.fixture
def global_cache(monkeypatch, tmp_path):
    """Install the global cache as src.cache_config does, then restore what was there."""
    monkeypatch.setattr(requests, "Session", requests.Session)
    monkeypatch.setattr(requests.sessions, "Session", requests.sessions.Session)
    requests_cache.install_cache(
        str(tmp_path / "global"), allowable_codes=(200, 203, 300, 301), backend="sqlite"
    )


@pytest.fixture
def network(monkeypatch):
    """Fake the transport: {url: [(status, headers, body), ...]}, last entry repeats."""
    routes: dict[str, list] = {}
    hits: list[str] = []

    def send(adapter, request, **kwargs):
        hits.append(request.url)
        queue = routes.get(request.url)
        if queue is None:
            status, headers, body = 404, {}, ""
        else:
            status, headers, body = queue.pop(0) if len(queue) > 1 else queue[0]
        raw = HTTPResponse(
            body=io.BytesIO(body.encode()),
            status=status,
            headers=headers,
            preload_content=False,
            request_url=request.url,
        )
        return adapter.build_response(request, raw)

    monkeypatch.setattr(HTTPAdapter, "send", send)
    return routes, hits


def page(body):
    return (200, {"Content-Type": "text/html"}, body)


def handle(url):
    values = [{"type": "URL", "data": {"format": "string", "value": url}}]
    return (200, {"Content-Type": "application/json"}, json.dumps({"values": values}))


def redirect(url):
    return (302, {"Location": url}, "")


def test_check_doi_via_api_reads_url_from_handle_values(monkeypatch):
    url = "https://example.org/journal/one/111"
    monkeypatch.setattr(
        doi,
        "get_doi_api",
        lambda _: {"responseCode": 1, "values": [{"type": "URL", "data": {"value": url}}]},
    )
    assert doi.check_doi_via_api("10.1000/x", url)
    assert not doi.check_doi_via_api("10.1000/x", "https://example.org/journal/one/999")


@pytest.mark.parametrize(
    "url1, url2",
    [
        ("http://www.example.org/abs/x?a=1", "https://example.org/x/"),
        ("https://example.org/a/b/10.1/x", "https://example.org/c/10.1/x"),
        (f"{OUP}/article-abstract/9/1/coab030/627", f"{OUP}/article/9/1/coab030/627"),
        (f"{OUP}/article-abstract/9/coab030", f"{OUP}/article-lookup/9/coab030"),
        (LOOKUP, f"{OUP}/article/9/1/coab030/627"),
        # The form the handle API returns for OUP DOIs.
        (
            f"{OUP}/article/doi/10.1093/conphys/coab030/627",
            f"{OUP}/article-abstract/9/1/coab030/627",
        ),
        (f"{OUP}/article-abstract/9/1/coab030/627", LOOKUP),
    ],
)
def test_urls_that_should_match(url1, url2):
    assert doi.are_urls_equal(url1, url2)


@pytest.mark.parametrize(
    "url1, url2",
    [
        ("https://example.org/journal/one/111", "https://example.org/books/two/999"),
        ("https://example.org/journal/one/111", "https://example.org/journal/one/999"),
        (LOOKUP, f"{OUP}/article/9/1/coab999/627"),
        (LOOKUP, "https://academic.oup.com/icb/article/9/1/coab030/627"),
        ("https://example.org", "https://example.org/journal/one/111"),
        ("https://a.example.org/x/y", "https://b.example.org/x/y"),
        ("/x/y", "/z/x/y"),
    ],
)
def test_urls_that_should_not_match(url1, url2):
    assert not doi.are_urls_equal(url1, url2)


@pytest.mark.parametrize(
    "url",
    [
        "https://example.org/article/123/",
        "https://example.org/article/123//?x=1#y",
        "https://example.org/",
        "https://example.org",
    ],
)
def test_empty_or_trailing_slash_slug_does_not_accept_unverified_doi(monkeypatch, url):
    checked = []
    monkeypatch.setattr(doi, "check_doi_via_api", lambda d, u: checked.append(d) or False)
    html = '<a href="https://doi.org/10.1111/unrelated.1">ref</a>'

    assert doi.parse_dois(html, url, "Rummer") == []
    assert checked == ["10.1111/unrelated.1"]


@pytest.mark.parametrize("suffix", ["/", "?src=1", "#top"])
def test_slug_is_found_despite_slash_query_or_fragment(suffix):
    html = "doi 10.1111/abc.123"
    url = f"https://example.org/article/abc.123{suffix}"
    assert doi.parse_dois(html, url, "Rummer") == ["10.1111/abc.123"]


@pytest.mark.parametrize("unfetched", [None, ""])
def test_unfetchable_doi_page_moves_on_with_original_html(monkeypatch, unfetched):
    html = "10.1111/first.1 10.1111/second.2"
    seen_html = []
    fetched = []

    def fake_redirect(d, url, expected_html, author):
        seen_html.append(expected_html)
        return True

    def fake_content(link):
        fetched.append(link)
        return unfetched if len(fetched) == 1 else "by Rummer"

    monkeypatch.setattr(doi, "check_doi_via_api", lambda d, u: True)
    monkeypatch.setattr(doi, "check_doi_via_redirect", fake_redirect)
    monkeypatch.setattr(doi, "get_doi_link", lambda d: f"https://doi.org/{d}")
    monkeypatch.setattr(doi, "get_url_content", fake_content)

    result = doi.parse_dois(html, "https://example.org/article/zzz", "Rummer")

    assert result == [fetched[1].removeprefix("https://doi.org/")]
    assert seen_html == [html, html]


@pytest.mark.parametrize("installed", [True, False])
def test_captcha_retry_sends_a_real_request(request, network, isolated, installed):
    if installed:
        request.getfixturevalue("global_cache")
    routes, hits = network
    start = "https://doi.org/10.1000/x"
    target = "https://publisher.test/article/x"
    routes[start] = [redirect(target)]
    routes[target] = [page('<div id="gs_captcha_ccl">'), page("article")]

    assert doi.check_doi_via_redirect("10.1000/x", target, "", "Rummer")
    assert hits == [start, target, start, target]
    assert max(isolated) <= 60
    if installed:
        assert len(requests_cache.get_cache().responses) == 0


def test_captcha_retries_are_bounded_and_short(network, isolated, global_cache):
    routes, hits = network
    routes["https://doi.org/10.1000/x"] = [page("recaptcha")]

    assert not doi.check_doi_via_redirect("10.1000/x", "https://p.test/a", "", "Rummer")
    assert len(hits) == 4
    assert sum(isolated) <= 120
    assert len(requests_cache.get_cache().responses) == 0


def test_captcha_cached_earlier_is_not_replayed(network, global_cache):
    routes, hits = network
    start = "https://doi.org/10.1000/x"
    routes[start] = [page("gs_captcha_ccl"), page("Rummer")]
    headers = {"User-Agent": "Googlebot/2.1 (+http://www.google.com/bot.html)"}
    requests.get(start, headers=headers, timeout=5)

    assert doi.check_doi_via_redirect("10.1000/x", "https://p.test/a", "", "Rummer")
    assert len(hits) == 2


def test_get_doi_verifies_parsed_candidates_end_to_end(network, global_cache):
    routes, _ = network
    article = "https://publisher.test/journal/one/111"
    wanted, unrelated = "10.1000/wanted", "10.1000/reference"
    routes[article] = [page(f"Rummer https://doi.org/{unrelated} https://doi.org/{wanted}")]
    for name, target in ((wanted, article), (unrelated, "https://publisher.test/journal/one/999")):
        routes[f"https://doi.org/api/handles/{name}"] = [handle(target)]
        routes[f"https://doi.org/{name}"] = [redirect(target)]
    routes["https://publisher.test/journal/one/999"] = [page("Rummer")]

    assert doi.get_doi(article, "Rummer") == wanted
    assert doi.parse_dois(routes[article][0][2], article, "Rummer") == [wanted]
    # Candidate order comes from a set, so also reject the reference DOI on its own.
    assert doi.parse_dois(f"Rummer https://doi.org/{unrelated}", article, "Rummer") == []
