"""A Crossref response whose body can't be used must not be cached (issue #126)."""

import http.server
import json
import threading

import pytest
import requests_cache

from src import crossref as cr

GOOD_WORK = {"status": "ok", "message": {"DOI": "10.1000/x"}}
GOOD_SEARCH = {"status": "ok", "message": {"items": [{"DOI": "10.1000/x", "title": ["A title"]}]}}
HTML = b"<html><body>Down for maintenance</body></html>"
BAD_BODIES = [
    HTML,
    b"",
    b"\xff\xfe\xfa",
    b'{"status": "ok", "message": {',
    b'["message"]',
    b'"message"',
    b'{"status": "ok"}',
    b'{"status": "ok", "message": "down"}',
    b'{"status": "ok", "message": {}}',
    b'{"status": "failed", "message": {"reason": "x"}}',
]


@pytest.fixture
def server():
    """Serve queued ``(status, headers, body)`` replies in order, then repeat the last."""
    replies: list[tuple[int, dict, bytes]] = []
    hits: list[str] = []

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            hits.append(self.path)
            status, headers, body = replies.pop(0) if len(replies) > 1 else replies[0]
            self.send_response(status)
            for name, value in headers.items():
                self.send_header(name, value)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass

    httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{httpd.server_port}/works", replies, hits
    httpd.shutdown()
    httpd.server_close()


def _ok(body) -> tuple[int, dict, bytes]:
    return 200, {}, body if isinstance(body, bytes) else json.dumps(body).encode()


@pytest.fixture
def crossref(monkeypatch, tmp_path, server):
    """Point the module at the local server, keeping the production session settings."""
    url, replies, hits = server
    settings = cr._crossref_session.settings
    session = requests_cache.CachedSession(
        str(tmp_path / "http"),
        backend="sqlite",
        expire_after=settings.expire_after,
        allowable_codes=settings.allowable_codes,
        filter_fn=settings.filter_fn,
    )
    monkeypatch.setattr(cr, "_crossref_session", session)
    monkeypatch.setattr(cr, "CROSSREF_WORKS", url)
    monkeypatch.setattr(cr, "_CACHE_ROOT", str(tmp_path))
    monkeypatch.setattr(cr, "_crossref_title_cache", None)
    monkeypatch.setattr(cr, "_logged_failures", set())
    return replies, hits


def _forget_title_cache() -> None:
    """Make the next title search go through the HTTP cache again."""
    cr._crossref_title_cache = None
    cr._title_cache_file().unlink(missing_ok=True)


def test_works_retries_after_html_200(crossref):
    replies, hits = crossref
    replies += [_ok(HTML), _ok(GOOD_WORK)]

    with pytest.raises(cr.CrossrefUnavailableError):
        cr.get_crossref_works_response("10.1000/x")
    assert cr.get_crossref_works_response("10.1000/x") == GOOD_WORK
    assert cr.get_crossref_works_response("10.1000/x") == GOOD_WORK
    assert len(hits) == 2


def test_title_search_retries_after_html_200(crossref):
    replies, hits = crossref
    replies += [_ok(HTML), _ok(GOOD_SEARCH)]

    assert cr.search_doi_by_title("A title", "") is None
    assert cr.search_doi_by_title("A title", "") == "10.1000/x"
    _forget_title_cache()
    assert cr.search_doi_by_title("A title", "") == "10.1000/x"
    assert len(hits) == 2


def test_empty_search_result_is_cached(crossref):
    replies, hits = crossref
    replies.append(_ok({"status": "ok", "message": {"items": []}}))

    assert cr.search_doi_by_title("A title", "") is None
    _forget_title_cache()
    assert cr.search_doi_by_title("A title", "") is None
    assert len(hits) == 1


@pytest.mark.parametrize("body", BAD_BODIES)
def test_unusable_body_is_not_cached(crossref, body):
    replies, hits = crossref
    replies.append(_ok(body))

    for _ in range(2):
        cr._crossref_session.get(cr.CROSSREF_WORKS)
    assert len(hits) == 2


def test_bad_entry_already_cached_is_replayed_once(crossref):
    replies, hits = crossref
    replies += [_ok(HTML), _ok(GOOD_WORK)]
    session = cr._crossref_session
    keep, session.settings.filter_fn = session.settings.filter_fn, None
    with pytest.raises(cr.CrossrefUnavailableError):
        cr.get_crossref_works_response("10.1000/x")
    session.settings.filter_fn = keep

    with pytest.raises(cr.CrossrefUnavailableError):
        cr.get_crossref_works_response("10.1000/x")
    assert len(hits) == 1
    assert cr.get_crossref_works_response("10.1000/x") == GOOD_WORK
    assert len(hits) == 2


def test_failed_forced_refresh_keeps_good_entry(crossref):
    replies, hits = crossref
    replies += [_ok(GOOD_WORK), (503, {}, b"busy")]

    assert cr.get_crossref_works_response("10.1000/x") == GOOD_WORK
    with pytest.raises(cr.CrossrefUnavailableError):
        cr.get_crossref_works_response("10.1000/x", force_refresh=True)
    assert cr.get_crossref_works_response("10.1000/x") == GOOD_WORK
    assert len(hits) == 2


def test_unusable_forced_refresh_is_retried(crossref):
    replies, hits = crossref
    replies += [_ok(GOOD_WORK), _ok(HTML), _ok(GOOD_WORK)]

    cr.get_crossref_works_response("10.1000/x")
    with pytest.raises(cr.CrossrefUnavailableError):
        cr.get_crossref_works_response("10.1000/x", force_refresh=True)
    assert cr.get_crossref_works_response("10.1000/x") == GOOD_WORK
    assert len(hits) == 3


@pytest.mark.parametrize("status", [300, 301])
def test_redirect_to_good_response_is_cached(crossref, status):
    replies, hits = crossref
    if status == 301:
        replies += [(301, {"Location": "/moved"}, b""), _ok(GOOD_WORK)]
        expected = 2
    else:
        # requests does not follow 300, so its own body is what gets checked
        replies.append((300, {}, json.dumps(GOOD_WORK).encode()))
        expected = 1

    assert cr.get_crossref_works_response("10.1000/x") == GOOD_WORK
    assert cr.get_crossref_works_response("10.1000/x") == GOOD_WORK
    assert len(hits) == expected
