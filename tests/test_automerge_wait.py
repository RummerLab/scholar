"""Offline test of the dependency auto-merge's wait for ``Release checks``."""

import os
import shutil
import subprocess
import textwrap
from pathlib import Path

import pytest

WORKFLOW = Path(__file__).resolve().parent.parent / ".github/workflows/dependabot-auto-merge.yml"
pytestmark = pytest.mark.skipif(
    os.name == "nt" or not shutil.which("bash"), reason="needs a POSIX bash"
)


def wait_script() -> str:
    """The shell script of the workflow's wait step."""
    text = WORKFLOW.read_text(encoding="utf-8")
    step = text.split("- name: Wait for Release checks on this commit\n", 1)[1]
    block = step.split("        run: |\n", 1)[1].split("\n      - name:", 1)[0]
    return textwrap.dedent(block)


@pytest.mark.parametrize(
    ("replies", "expected"),
    [
        (["missing", "in_progress", "success"], 0),
        (["ERROR", "queued", "success"], 0),
        (["failure"], 1),
        (["cancelled"], 1),
        (["skipped"], 1),
        (["missing"], 1),  # never appears: times out
    ],
)
def test_merge_waits_for_a_successful_release_check(tmp_path, replies, expected):
    (tmp_path / "replies").write_text("".join(f"{reply}\n" for reply in replies), "utf-8")
    # Each call prints the next reply (what --jq would give); the last one repeats.
    fake_gh = tmp_path / "gh"
    fake_gh.write_text(
        "#!/bin/sh\n"
        "reply=$(head -n 1 replies)\n"
        'if [ "$(wc -l < replies)" -gt 1 ]; then sed 1d replies > rest; mv rest replies; fi\n'
        '[ "$reply" != ERROR ] && echo "$reply"\n',
        "utf-8",
    )
    fake_gh.chmod(0o755)
    env = os.environ | {
        "PATH": f"{tmp_path}{os.pathsep}{os.environ['PATH']}",
        "REPO": "owner/repo",
        "HEAD_SHA": "abc123",
        "WAIT_SECONDS": "2",
        "POLL_SECONDS": "0.1",
    }

    result = subprocess.run(
        ["bash", "-c", wait_script()], cwd=tmp_path, env=env, capture_output=True, timeout=30
    )

    assert result.returncode == expected, result.stderr
