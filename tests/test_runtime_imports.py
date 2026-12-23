"""Import every runtime entry point in a fresh interpreter.

Other tests replace or never load some third-party packages, so a dependency
upgrade that breaks an import (as bibtexparser 2 broke scholarly) would pass them.
"""

import os
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]


@pytest.mark.parametrize(
    "statement",
    [
        "import main",
        "import src.scholar_fetcher",
        "import server",
        "import runpy, sys; sys.path.insert(0, 'scripts'); "
        "runpy.run_path('scripts/revalidate_doi_metrics.py')",
    ],
    ids=["main", "scholar_fetcher", "server", "revalidate_doi_metrics"],
)
def test_entry_point_imports_with_locked_dependencies(statement, tmp_path):
    result = subprocess.run(
        [sys.executable, "-c", statement],
        cwd=ROOT,
        env={**os.environ, "CACHE_DIR": str(tmp_path)},
        capture_output=True,
        text=True,
        timeout=60,
    )

    assert result.returncode == 0, result.stderr
