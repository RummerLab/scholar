"""Stand-in for the revalidation script in tests/smoke_cron.py."""

import sys

sys.path.insert(0, "/app")

from main import report  # noqa: E402 - the stub main.py installed next to this

if __name__ == "__main__":
    report("revalidate")
