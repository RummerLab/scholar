"""Loaded by every job's Python in tests/smoke_cron.py, through PYTHONPATH.

Reports how cron started the real script, which then runs as usual. The job
runner itself uses ``python -I``, which ignores PYTHONPATH.
"""

import json
import os
import pwd
import sys
from pathlib import Path

NAMES = json.loads(os.environ.get("SMOKE_NAMES", "[]"))
job = sys.orig_argv[2:]

seen = {
    "job": job,
    "user": pwd.getpwuid(os.getuid()).pw_name,
    "cwd": os.getcwd(),
    "python": sys.executable,
    "env": {name: os.environ.get(name) for name in [*NAMES, "HOME"]},
}
# Hex keeps the fake secrets out of the logs, which the test also checks.
print("SMOKE " + json.dumps(seen).encode().hex(), flush=True)
for directory in ("scholar_data", "cache"):
    Path("/app", directory, "smoke.txt").write_text("written", encoding="utf-8")

# The first scholar fails, so the test can show that the others still run.
if "ynWS968AAAAJ" in job:
    os._exit(1)
