"""Import every runtime entry point in a fresh interpreter.

Other tests replace or never load some third-party packages, so a dependency
upgrade that breaks an import (as bibtexparser 2 broke scholarly) would pass them.
"""

import os
import shutil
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


def test_dotenv_settings_reach_the_http_cache(tmp_path):
    """main.py imports src.cache_config before anything else reads .env."""
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "__init__.py").touch()
    shutil.copy(ROOT / "src" / "cache_config.py", tmp_path / "src")
    (tmp_path / ".env").write_text("CACHE_DIR=from-dotenv\nCACHE_EXPIRE_SECONDS=123\n")
    (tmp_path / "run.py").write_text(
        "from src import cache_config as c\nprint(c.CACHE_DIR, c.EXPIRE_AFTER)\n"
    )
    env = {k: v for k, v in os.environ.items() if not k.startswith("CACHE_")}

    result = subprocess.run(
        [sys.executable, "run.py"], cwd=tmp_path, env=env, capture_output=True, text=True
    )

    assert result.stdout == "from-dotenv 123\n", result.stderr
