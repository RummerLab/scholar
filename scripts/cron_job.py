#!/usr/bin/env python3
"""Run a scheduled job from Debian cron inside the cron container.

Cron gives jobs a bare environment and this must write to ``docker logs``, so
``scripts/scholar.cron`` starts it as root: it reads the container environment
from PID 1 (never writing it to disk) and runs each command as ``app_user``.
It is installed root-owned outside ``/app``, so ``app_user`` cannot change it.
Standard library only.
"""

import fcntl
import os
import pwd
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path

APP_DIR = "/app"
APP_USER = "app_user"
SCHOLAR_IDS = ("ynWS968AAAAJ", "g9B1IoQAAAAJ", "cXDRggIAAAAJ")
# Where the jobs write (two volumes and the log of src/logger.py); a manual
# `docker exec` as root can leave files there.
WRITABLE_DIRS = ("/app/scholar_data", "/app/cache", "/app/src/logs")
CONTAINER_ENVIRON = Path("/proc/1/environ")
LOCK_FILE = Path("/run/scholar_cron.lock")
LOCK_WAIT_SECONDS = 12 * 60 * 60
# Bounds a hung command so that it cannot hold the lock for ever.
COMMAND_TIMEOUT_SECONDS = 6 * 60 * 60

JOBS = {
    "scrape": [["main.py", scholar_id] for scholar_id in SCHOLAR_IDS],
    "revalidate": [["scripts/revalidate_doi_metrics.py"]],
}


def log(message: str) -> None:
    print(f"{datetime.now().isoformat(timespec='seconds')} cron_job: {message}", flush=True)


def parse_environ(raw: bytes) -> dict[str, str]:
    """Parse NUL-separated ``KEY=value`` entries; values may hold any other byte."""
    entries = (os.fsdecode(entry).partition("=") for entry in raw.split(b"\0"))
    return {key: value for key, separator, value in entries if key and separator}


def give_to_user(directory: str, uid: int, gid: int) -> None:
    """Hand ``directory`` and its contents to ``uid`` without following symlinks."""
    for _, dirs, files, dir_fd in os.fwalk(directory):
        for name in [".", *dirs, *files]:
            try:
                info = os.stat(name, dir_fd=dir_fd, follow_symlinks=False)
                if (info.st_uid, info.st_gid) != (uid, gid):
                    os.chown(name, uid, gid, dir_fd=dir_fd, follow_symlinks=False)
            except FileNotFoundError:
                continue  # e.g. a SQLite journal that the web container just removed


def acquire_lock(lock_file, wait_seconds: float, poll_seconds: float = 30) -> bool:
    """Take an exclusive lock, waiting for a job that is still running."""
    deadline = time.monotonic() + wait_seconds
    waiting = False
    while True:
        try:
            fcntl.flock(lock_file, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return True
        except BlockingIOError:
            if time.monotonic() >= deadline:
                return False
            if not waiting:
                log("waiting for the previous job to finish")
                waiting = True
            time.sleep(poll_seconds)


def run_commands(commands: list[list[str]], **run_options) -> int:
    """Run every command with this interpreter; return 1 if any of them failed."""
    failures = 0
    for command in commands:
        label = " ".join(command)
        log(f"starting {label}")
        try:
            code = subprocess.run(
                [sys.executable, "-u", *command], timeout=COMMAND_TIMEOUT_SECONDS, **run_options
            ).returncode
        except (OSError, subprocess.SubprocessError) as error:
            log(f"FAILED {label}: {error}")
            failures += 1
            continue
        if code:
            log(f"FAILED {label}: exit code {code}")
            failures += 1
        else:
            log(f"finished {label}")
    return 1 if failures else 0


def main(argv: list[str]) -> int:
    if len(argv) < 1 or argv[0] not in JOBS:
        log(f"usage: cron_job.py {'|'.join(JOBS)}")
        return 2
    user = pwd.getpwnam(APP_USER)
    env = parse_environ(CONTAINER_ENVIRON.read_bytes())
    env.update(HOME=user.pw_dir, USER=APP_USER, LOGNAME=APP_USER)

    with LOCK_FILE.open("w") as lock_file:
        if not acquire_lock(lock_file, LOCK_WAIT_SECONDS):
            log(f"FAILED {argv[0]}: the previous job is still running")
            return 1
        for directory in WRITABLE_DIRS:
            if not os.path.isdir(directory):
                continue  # the job creates it, as app_user
            try:
                give_to_user(directory, user.pw_uid, user.pw_gid)
            except OSError as error:
                log(f"cannot fix ownership under {directory}: {error}")
        return run_commands(
            JOBS[argv[0]],
            cwd=APP_DIR,
            env=env,
            user=user.pw_uid,
            group=user.pw_gid,
            extra_groups=os.getgrouplist(APP_USER, user.pw_gid),
        )


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
