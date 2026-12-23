"""
Shared setup for scripts in this folder.

Use setup_script() at the start of each script so project root is on sys.path
and cache/proxy config (including TOR_PROXY from .env) is loaded.
"""

import os
import sys

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
PROJECT_ROOT = os.path.dirname(SCRIPT_DIR)


def scholar_data_dir() -> str:
    """Absolute ``SCHOLAR_DATA_DIR``; a relative one is under the project root."""
    return os.path.abspath(
        os.path.join(PROJECT_ROOT, os.environ.get("SCHOLAR_DATA_DIR", "scholar_data"))
    )


def setup_script() -> None:
    """Add script dir and project root to sys.path; load cache/proxy config (e.g. TOR_PROXY)."""
    if SCRIPT_DIR not in sys.path:
        sys.path.insert(0, SCRIPT_DIR)
    if PROJECT_ROOT not in sys.path:
        sys.path.insert(0, PROJECT_ROOT)
    import src.cache_config  # noqa: E402, F401
