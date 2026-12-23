"""Pytest configuration and shared fixtures."""

import pytest

from src import google_search_budget


def pytest_configure(config):
    """Register custom markers."""
    config.addinivalue_line(
        "markers",
        "integration: marks tests as integration tests (require network, external services)",
    )
    config.addinivalue_line(
        "markers",
        "credentials: marks tests that require google-credentials.json",
    )


@pytest.fixture(autouse=True)
def _fresh_google_search_budget(tmp_path_factory, monkeypatch):
    """Each test starts with a full search budget and no remembered misses."""
    path = tmp_path_factory.mktemp("google") / "misses.json"
    monkeypatch.setattr(google_search_budget, "MISSES_PATH", path)
    google_search_budget.reset()
