"""One logging setup: each message goes to stdout once, and no log file is written."""

import json
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).parent.parent
SCRIPT = """
from src.logging_config import setup_logging
setup_logging()
from src.logger import print_error, print_info, print_misc, print_warn
print_error("an error"); print_warn("a warning"); print_info("some info"); print_misc("a", 100, "%s")
"""


@pytest.mark.parametrize("log_format", ["text", "json"])
def test_each_message_is_written_once_to_stdout(log_format):
    env = {"LOG_FORMAT": log_format, "PATH": "", "SystemRoot": "C:\\Windows"}
    result = subprocess.run(
        [sys.executable, "-c", SCRIPT],
        cwd=ROOT,
        env=env,
        capture_output=True,
        text=True,
        check=True,
    )
    lines = result.stdout.splitlines()
    assert result.stderr == ""
    assert len(lines) == 4
    if log_format == "json":
        records = [json.loads(line) for line in lines]
        assert [r["level"] for r in records] == ["ERROR", "WARNING", "INFO", "INFO"]
        assert records[-1]["message"] == "a 100 %s"
    else:
        assert lines[-1].endswith("INFO - src.logger - a 100 %s")


def test_importing_the_logger_configures_nothing():
    code = "import logging, src.logger; print(len(logging.root.handlers))"
    result = subprocess.run(
        [sys.executable, "-c", code], cwd=ROOT, capture_output=True, text=True, check=True
    )
    assert result.stdout == "0\n"
