"""Stand-in for /app/main.py in tests/smoke_cron.py: reports how cron started it."""

import json
import os
import pwd
import sys
from pathlib import Path

NAMES = json.loads(os.environ.get("SMOKE_NAMES", "[]"))


def report(label: str) -> None:
    seen = {
        "job": label,
        "user": pwd.getpwuid(os.getuid()).pw_name,
        "cwd": os.getcwd(),
        "python": sys.executable,
        "env": {name: os.environ.get(name) for name in [*NAMES, "HOME"]},
    }
    # Hex keeps the fake secrets out of the logs, which the test also checks.
    print("SMOKE " + json.dumps(seen).encode().hex(), flush=True)
    for directory in ("scholar_data", "cache"):
        Path(directory, "smoke.txt").write_text(label, encoding="utf-8")


if __name__ == "__main__":
    report(sys.argv[1])
    # The first scholar fails, so the test can show that the others still run.
    sys.exit(1 if sys.argv[1] == "ynWS968AAAAJ" else 0)
