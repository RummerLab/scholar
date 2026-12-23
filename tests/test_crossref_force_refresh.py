"""A forced Crossref refresh must reach the server despite the global HTTP cache."""

import http.server
import json
import threading

import pytest
import requests
import requests_cache

from src import crossref as cr


@pytest.fixture
def server():
    hits: list[str] = []

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            hits.append(self.path)
            self.send_response(200)
            self.end_headers()
            self.wfile.write(json.dumps({"hit": len(hits)}).encode())

        def log_message(self, *args):
            pass

    httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{httpd.server_port}/works", hits
    httpd.shutdown()
    httpd.server_close()


@pytest.fixture
def global_cache(monkeypatch, tmp_path):
    """Install the global cache as src.cache_config does, then restore what was there."""
    monkeypatch.setattr(requests, "Session", requests.Session)
    monkeypatch.setattr(requests.sessions, "Session", requests.sessions.Session)
    requests_cache.install_cache(str(tmp_path / "global"))


def test_forced_refresh_reaches_the_server(monkeypatch, tmp_path, server, global_cache):
    url, hits = server
    monkeypatch.setattr(cr, "CROSSREF_WORKS", url)
    monkeypatch.setattr(
        cr, "_crossref_session", requests_cache.CachedSession(str(tmp_path / "crossref"))
    )

    assert cr.get_crossref_works_response("10.1000/x") == {"hit": 1}
    assert cr.get_crossref_works_response("10.1000/x", force_refresh=True) == {"hit": 2}
    assert cr.get_crossref_works_response("10.1000/x", force_refresh=True) == {"hit": 3}
    # The forced response replaces the cached one.
    assert cr.get_crossref_works_response("10.1000/x") == {"hit": 3}
    assert len(hits) == 3
