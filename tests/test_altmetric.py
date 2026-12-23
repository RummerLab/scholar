"""Tests for Altmetric fetcher."""

import http.server
import json
import threading
from types import SimpleNamespace

import pytest
import requests_cache

from src import altmetric as am
from src import scholar_citations as sc
from src.altmetric import (
    AltmetricUnavailableError,
    ScrapedAltmetricDetails,
    fetch_altmetric_details,
)


@pytest.mark.integration
def test_fetch_altmetric_details_returns_result():
    """Fetch Altmetric details for a known DOI."""
    doi = "10.1038/nclimate2195"
    result = fetch_altmetric_details(doi)
    assert result is not None
    assert isinstance(result, ScrapedAltmetricDetails)
    assert result.doi == doi
    assert result.title or result.journal or result.authors or result.year


@pytest.mark.integration
def test_fetch_altmetric_details_invalid_doi():
    """A non-existent DOI is untracked, unless Altmetric refuses the request."""
    try:
        result = fetch_altmetric_details("10.9999/nonexistent-doi-xyz")
    except AltmetricUnavailableError as e:
        pytest.skip(f"Altmetric unavailable: {e}")
    assert result is None


@pytest.fixture
def altmetric_server(monkeypatch, tmp_path):
    """Local stand-in for the details page (behind a redirect) and the badge embed."""
    state = SimpleNamespace(version=1, hits=[])

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            path = self.path.split("?")[0]
            state.hits.append(path)
            if path.startswith("/details/doi/"):
                self.send_response(301)
                self.send_header("Location", "/details/1")
                self.end_headers()
                return
            self.send_response(200)
            self.end_headers()
            if path == "/details/1":
                body = f'<div class="document-header"><h1>v{state.version}</h1></div>'
            else:
                body = json.dumps({"score": state.version})
            self.wfile.write(body.encode())

        def log_message(self, *args):
            pass

    httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{httpd.server_port}"
    monkeypatch.setattr(am, "ALT_DETAILS_BASE", f"{base}/details/doi")
    monkeypatch.setattr(am, "ALT_EMBED_BASE", f"{base}/id")
    monkeypatch.setattr(am, "get_request_proxy_chain", lambda: [None])
    for name in ("_altmetric_session", "_altmetric_embed_session"):
        session = requests_cache.CachedSession(str(tmp_path / name), allowable_codes=(200, 301))
        session.trust_env = False
        monkeypatch.setattr(am, name, session)
    yield state
    httpd.shutdown()
    httpd.server_close()


def test_forced_refresh_reaches_the_server(monkeypatch, tmp_path, altmetric_server):
    monkeypatch.setattr(sc, "CACHE_DIR", str(tmp_path))
    crossref = SimpleNamespace(authors=["Jodie Rummer"], author_families=["Rummer"])
    monkeypatch.setattr(sc, "get_crossref_metadata_cached", lambda *_a, **_k: crossref)
    every_url = ["/details/doi/10.1000/x", "/details/1", "/id/1"]

    def fetch(**kwargs):
        result = sc.fetch_altmetric_score("10.1000/x", **kwargs)
        return result.details["title"], result.score

    assert fetch() == ("v1", 1)
    altmetric_server.version = 2
    altmetric_server.hits.clear()

    assert fetch(force_refresh=True) == ("v2", 2)
    assert altmetric_server.hits == every_url
    # The forced responses replace the cached ones.
    details = am.fetch_altmetric_details("10.1000/x")
    assert (details.title, details.score) == ("v2", 2)
    assert altmetric_server.hits == every_url
