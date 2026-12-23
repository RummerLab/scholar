"""Offline test of the release workflow's tag job."""

import os
import shutil
import subprocess
import textwrap
from pathlib import Path

import pytest

WORKFLOW = Path(__file__).resolve().parent.parent / ".github/workflows/docker-release.yml"
pytestmark = pytest.mark.skipif(
    os.name == "nt" or not shutil.which("bash"), reason="needs a POSIX bash"
)


def tag_script() -> str:
    """The shell script of the workflow's tag step."""
    text = WORKFLOW.read_text(encoding="utf-8")
    step = text.split("- name: Require an existing stable tag on main\n", 1)[1]
    block = step.split("        run: |\n", 1)[1].split("\n  checks:", 1)[0]
    return textwrap.dedent(block)


@pytest.mark.parametrize(("tag", "passes"), [("v1.2.3", True), ("v1.2.4", False)])
def test_tag_must_match_the_project_version(tmp_path, tag, passes):
    env = os.environ | {
        "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_AUTHOR_NAME": "t",
        "GIT_AUTHOR_EMAIL": "t@example.test",
        "GIT_COMMITTER_NAME": "t",
        "GIT_COMMITTER_EMAIL": "t@example.test",
        "TAG": tag,
        "GITHUB_OUTPUT": str(tmp_path / "output"),
    }

    def git(*args):
        subprocess.run(["git", *args], cwd=tmp_path, env=env, check=True, capture_output=True)

    git("init", "--initial-branch=main")
    (tmp_path / "pyproject.toml").write_text('[project]\nversion = "1.2.3"\n', "utf-8")
    git("add", "pyproject.toml")
    git("commit", "-m", "release")
    git("tag", tag)
    git("remote", "add", "origin", str(tmp_path))

    result = subprocess.run(
        ["bash", "-c", tag_script()], cwd=tmp_path, env=env, capture_output=True, timeout=30
    )

    assert (result.returncode == 0) == passes, result.stderr
    assert (tmp_path / "output").exists() == passes
