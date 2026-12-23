"""Import third-party entry points that the other tests replace or never load."""


def test_scholar_fetcher_imports_with_locked_dependencies():
    # A transitive major upgrade can break scholarly at import time.
    from src import scholar_fetcher

    assert scholar_fetcher.scholarly is not None
