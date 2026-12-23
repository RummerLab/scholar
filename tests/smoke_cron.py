"""Run scheduled jobs in the built cron image: python -m tests.smoke_cron --image IMAGE.

Requires Docker. Starts the image with its own command, so Debian cron itself
runs the real scripts, without external networking. Only the times in the
installed crontab are changed, so that the jobs fire within a couple of minutes.
"""

import argparse
import json
import subprocess
import time
from pathlib import Path

from tests.api_support import SCHOLARS

PROBE_DIR = Path(__file__).resolve().parent / "cron_smoke"
SECRET = "fake-s3cret"
ENV = {
    "SOCKS5_PROXIES": f"host1:1080|user 1|{SECRET} \"q\" 'q' ; * @ % $HOME `id`\nhost2:1080|u2|p=2",
    "TOR_PROXY": "http://tor:3128",
    "CACHE_DIR": "cache",
    "FRESH_DATA_SECONDS": "82800",
}


def docker(*args: str, check: bool = True) -> str:
    """Run a docker command and return its stdout and stderr together."""
    result = subprocess.run(
        ["docker", *args], stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True
    )
    if check and result.returncode:
        raise RuntimeError(f"docker {args[0]} failed: {result.stdout}")
    return result.stdout


def wait_for_logs(container: str, *expected: str, timeout: int = 200) -> str:
    deadline = time.monotonic() + timeout
    while True:
        logs = docker("logs", container)
        if all(text in logs for text in expected):
            return logs
        if time.monotonic() > deadline:
            raise AssertionError(f"Timed out waiting for {expected}; logs:\n{logs}")
        time.sleep(5)


def check_scheduled_jobs(container: str) -> None:
    """Let cron fire both jobs; fresh data means the scrape needs no network."""
    for scholar_id, _, _ in SCHOLARS:
        # Timestamped inside the container, so that its clock decides freshness.
        docker(
            "exec",
            "--user",
            "app_user",
            container,
            "sh",
            "-c",
            'printf \'{"last_fetched": "%s"}\' "$(date +%Y-%m-%dT%H:%M:%S)" > "scholar_data/$1.json"',
            "sh",
            scholar_id,
        )
    # Root-owned leftovers, as from a manual `docker exec`, must not block a job.
    leftovers = "scholar_data/smoke.txt cache/smoke.txt src/logs/app.log"
    docker("exec", container, "sh", "-ec", f"mkdir -p src/logs; touch {leftovers}")
    docker("exec", container, "sed", "-i", r"s/^0 [0-9]* /* * /", "/etc/cron.d/scholar_cron")

    logs = wait_for_logs(
        container,
        "FAILED main.py ynWS968AAAAJ: exit code 1",
        "finished main.py g9B1IoQAAAAJ",
        "finished main.py cXDRggIAAAAJ",
        "finished scripts/revalidate_doi_metrics.py",
    )
    assert logs.count("Data is fresh") >= 2, "main.py did not run to completion"
    assert SECRET not in logs, "An environment value reached the logs"
    reports = [
        json.loads(bytes.fromhex(line.removeprefix("SMOKE ")))
        for line in logs.splitlines()
        if line.startswith("SMOKE ")
    ]
    expected_env = ENV | {"PLAYWRIGHT_BROWSERS_PATH": "/ms-playwright", "HOME": "/home/app_user"}
    expected_jobs = {f"main.py {s[0]}" for s in SCHOLARS} | {"scripts/revalidate_doi_metrics.py"}
    assert {" ".join(r["job"]) for r in reports} == expected_jobs
    for report in reports:
        assert report["user"] == "app_user", report["user"]
        assert report["cwd"] == "/app", report["cwd"]
        assert report["python"] == "/usr/local/bin/python", report["python"]
        assert report["env"] == expected_env, f"Environment differs for {report['job']}"


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--image", required=True)
    image = parser.parse_args().image

    environment = ENV | {
        "SMOKE_NAMES": json.dumps([*ENV, "PLAYWRIGHT_BROWSERS_PATH"]),
        "PYTHONPATH": "/smoke",
    }
    env_args = [arg for name, value in environment.items() for arg in ("-e", f"{name}={value}")]
    container = docker(
        "run",
        "-d",
        "--network",
        "none",
        "-v",
        "/app/scholar_data",
        "-v",
        "/app/cache",
        "-v",
        f"{PROBE_DIR}:/smoke:ro",
        *env_args,
        image,
    ).strip()
    try:
        check_scheduled_jobs(container)
        print("Cron smoke check passed")
    finally:
        print(docker("logs", container, check=False).replace(SECRET, "[redacted]"))
        docker("rm", "-f", "-v", container, check=False)


if __name__ == "__main__":
    main()
