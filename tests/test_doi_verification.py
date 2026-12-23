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
    """Fresh module caches and state, no global HTTP cache and no real sleeping."""
    # Importing the app elsewhere in the suite installs the global cache.
    monkeypatch.setattr(requests, "Session", requests_cache.OriginalSession)
    monkeypatch.setattr(requests.sessions, "Session", requests_cache.OriginalSession)
    sleeps: list[float] = []
    monkeypatch.setattr(doi.time, "sleep", sleeps.append)
    monkeypatch.setattr(doi, "last_scraped", {})
    monkeypatch.setattr(doi, "sites_blocking_scrappers", [])
    for cached in (
        doi.check_doi_via_redirect,
        doi._fetch_json,
        doi.get_url_content_using_requests,
        doi.get_url_content_using_scrapling,
    ):
        cached.cache_clear()
    return sleeps


@pytest.fixture
def global_cache(isolated, tmp_path):
    """Install the global cache as src.cache_config does; `isolated` restores it."""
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
def test_slug_is_found_despite_slash_query_or_fragment(monkeypatch, suffix):
    monkeypatch.setattr(doi, "check_doi_via_api", lambda d, u: True)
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
    routes["https://doi.org/10.1000/x"] = [page('<form id="captcha-form">')]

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


SD = "https://www.sciencedirect.com/science/article"
PII = "S1095643313002031"
LINKINGHUB = f"https://linkinghub.elsevier.com/retrieve/pii/{PII}"
VIEW = "https://example.org/journal/view"


@pytest.mark.parametrize(
    "url1, url2",
    [
        (f"{VIEW}?id=1", f"{VIEW}?id=2"),
        (f"{VIEW}?123", f"{VIEW}?456"),
        (f"{VIEW}?id=1&utm_source=a", f"{VIEW}?id=2&utm_source=a"),
        (
            "https://journals.plos.org/plosone/article?id=10.1371/journal.pone.1",
            "https://journals.plos.org/plosone/article?id=10.1371/journal.pone.2",
        ),
        (LINKINGHUB, f"{SD}/pii/S0000000000000000"),
        (LINKINGHUB, "https://other.example.org/science/article/pii/" + PII),
    ],
)
def test_different_identifiers_do_not_match(url1, url2):
    assert not doi.are_urls_equal(url1, url2)


@pytest.mark.parametrize(
    "url1, url2",
    [
        (f"{VIEW}?id=1&utm_source=a", f"{VIEW}?id=1&utm_source=b&casa_token=z"),
        (f"{VIEW}?casa_token=a:b", f"{VIEW}?casa_token=c:d"),
        (f"{VIEW}?id=1", VIEW),
        (f"{VIEW}?id=1", f"{VIEW}?id=1&page=2"),
        (f"{SD}/pii/{PII}?via%3Dihub", f"{SD}/pii/{PII}?dgcid=rss"),
        (LINKINGHUB, f"{SD}/abs/pii/{PII}"),
        (f"{SD}/pii/{PII}", LINKINGHUB),
    ],
)
def test_same_identifier_still_matches(url1, url2):
    assert doi.are_urls_equal(url1, url2)


def test_elsevier_doi_verifies_through_host_alias(monkeypatch):
    monkeypatch.setattr(doi, "get_doi_resolved_link", lambda d: LINKINGHUB)
    assert doi.check_doi_via_api("10.1016/x", f"{SD}/abs/pii/{PII}")


@pytest.mark.parametrize(
    "html",
    [
        '<script src="https://www.google.com/recaptcha/api.js"></script><p>Abstract</p>',
        '<div class="g-recaptcha" data-sitekey="k"></div>',
        '<div class="recaptcha-form">Email this article</div>',
        "<title>Robotics in reef surveys</title>",
    ],
)
def test_article_pages_with_recaptcha_are_not_captcha_pages(html):
    assert not doi.has_captcha(html)


@pytest.mark.parametrize(
    "html",
    [
        '<div id="gs_captcha_ccl">',
        '<form id="captcha-form" action="index" method="post">',
        '<div class="rc-doscaptcha-body">',
        "<title>Are you a robot?</title>",
    ],
)
def test_challenge_pages_are_detected(html):
    assert doi.has_captcha(html)


def test_short_slug_match_does_not_hide_later_candidates(monkeypatch):
    html = "10.1000/reference.2012 then 10.1000/wanted"
    monkeypatch.setattr(doi, "check_doi_via_api", lambda d, u: d == "10.1000/wanted")
    monkeypatch.setattr(doi, "check_doi_via_redirect", lambda *args: True)
    monkeypatch.setattr(doi, "get_doi_link", lambda d: f"https://doi.org/{d}")
    monkeypatch.setattr(doi, "get_url_content", lambda link: "Rummer")

    result = doi.parse_dois(html, "https://example.org/article/2012", "Rummer")

    assert result == ["10.1000/wanted"]


def test_candidates_are_tried_in_page_order(monkeypatch):
    names = [f"10.1000/item.{n}" for n in (7, 3, 9, 1, 8, 2, 6, 4, 5)]
    checked = []
    monkeypatch.setattr(doi, "check_doi_via_api", lambda d, u: checked.append(d) or False)

    doi.parse_dois(" ".join(names + [f"{names[0]}/full"]), "https://p.test/zzz", "Rummer")

    assert checked == names
    meta = "\n".join(f'<meta name="citation_doi" content="{n}">' for n in names)
    assert doi.extract_doi_metadata(meta) == names


@pytest.fixture
def no_browser(monkeypatch):
    monkeypatch.setattr(doi, "_fetch_html_with_stealthy_fetcher", lambda url: None)
    monkeypatch.setattr(doi, "_fetch_html_with_fetcher_session", lambda url: None)


def new_run():
    doi.get_url_content_using_requests.cache_clear()
    doi.get_url_content_using_scrapling.cache_clear()
    doi.last_scraped.clear()


ARTICLE = "https://publisher.test/article/x"
CHALLENGE = "https://publisher.test/challenge"


@pytest.mark.parametrize("installed", [True, False])
@pytest.mark.parametrize("redirected", [True, False])
def test_captcha_page_is_neither_content_nor_cached(
    request, network, no_browser, installed, redirected
):
    if installed:
        request.getfixturevalue("global_cache")
    routes, hits = network
    captcha = page('<div id="gs_captcha_ccl">')
    if redirected:
        routes[ARTICLE] = [redirect(CHALLENGE), page("article")]
        routes[CHALLENGE] = [captcha]
    else:
        routes[ARTICLE] = [captcha, page("article")]

    assert doi.get_url_content(ARTICLE) is None
    new_run()
    assert doi.get_url_content(ARTICLE) == "article"
    new_run()
    real_requests = len(hits)
    assert doi.get_url_content(ARTICLE) == "article"
    # The good page is still cached as before.
    assert len(hits) == real_requests + (0 if installed else 1)


@pytest.mark.parametrize("url", [ARTICLE, f"{ARTICLE}.pdf"])
def test_captcha_cached_earlier_is_not_used_as_content(
    monkeypatch, network, global_cache, no_browser, url
):
    routes, hits = network
    routes[url] = [page("gs_captcha_ccl"), page("article")]
    monkeypatch.setattr(doi, "get_content_from_pdf", lambda content, u: content.decode())
    headers = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"}
    requests.get(url, headers=headers, timeout=5)

    assert doi.get_url_content(url) == "article"
    assert len(hits) == 2


def test_browser_captcha_page_falls_back_then_fails(monkeypatch):
    monkeypatch.setattr(doi, "sites_blocking_scrappers", ["publisher.test"])
    monkeypatch.setattr(doi, "_fetch_html_with_stealthy_fetcher", lambda u: "gs_captcha_ccl")
    monkeypatch.setattr(doi, "_fetch_html_with_fetcher_session", lambda u: "article")
    assert doi.get_url_content(ARTICLE) == "article"

    new_run()
    monkeypatch.setattr(doi, "_fetch_html_with_fetcher_session", lambda u: "gs_captcha_ccl")
    assert doi.get_url_content(ARTICLE) is None


def test_blocked_site_is_still_recorded_when_403_is_a_challenge_page(network, no_browser):
    routes, _ = network
    routes[ARTICLE] = [(403, {"Content-Type": "text/html"}, '<form id="captcha-form">')]

    assert doi.get_url_content(ARTICLE) is None
    assert doi.sites_blocking_scrappers == ["publisher.test"]


def test_captcha_cached_under_a_redirect_target_is_not_replayed(network, global_cache):
    routes, _ = network
    routes[ARTICLE] = [redirect(CHALLENGE)]
    routes[CHALLENGE] = [page("gs_captcha_ccl"), page("article")]
    headers = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"}
    requests.get(ARTICLE, headers=headers, timeout=5)

    assert doi.get_url_content(ARTICLE) == "article"
