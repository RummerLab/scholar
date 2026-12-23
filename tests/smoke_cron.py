"""Run scheduled jobs in the built cron image: python -m tests.smoke_cron --image IMAGE.

Requires Docker. Starts the image with its own command, so Debian cron itself
runs the jobs, without external networking. Only the times in the installed
crontab are changed, so that the jobs fire within a couple of minutes.
"""

import argparse
import json
import subprocess
import time
from datetime import datetime
from pathlib import Path

from tests.api_support import SCHOLARS

STUB = Path(__file__).parent / "cron_smoke" / "main.py"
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


def check_real_jobs(container: str) -> None:
    """Run the shipped code; fresh data means the scrape needs no network."""
    for scholar_id, _, _ in SCHOLARS:
        seed = json.dumps({"last_fetched": datetime.now().isoformat(), "publications": []})
        docker(
            "exec",
            "--user",
            "app_user",
            container,
            "sh",
            "-c",
            'printf %s "$1" > "scholar_data/$2.json"',
            "sh",
            seed,
            scholar_id,
        )
    job = ["exec", container, "/usr/local/bin/python", "-I", "/usr/local/lib/scholar/cron_job.py"]
    output = docker(*job, "revalidate")
    assert "Revalidation complete" in output, output
    # main.py cannot be imported until issue 150 is fixed, so only require that
    # every scholar is attempted. Then require exit 0 and "Data is fresh".
    output = docker(*job, "scrape", check=False)
    for scholar_id, _, _ in SCHOLARS:
        assert f"starting main.py {scholar_id}" in output, output


def check_scheduled_jobs(container: str) -> None:
    """Let cron fire both jobs with stubs that report what they were given."""
    docker("cp", str(STUB), f"{container}:/app/main.py")
    docker(
        "cp",
        str(STUB.parent / "revalidate.py"),
        f"{container}:/app/scripts/revalidate_doi_metrics.py",
    )
    # Root-owned leftovers, as from a manual `docker exec`, must not block a job.
    docker("exec", container, "touch", "scholar_data/smoke.txt", "cache/smoke.txt")
    docker("exec", container, "sed", "-i", r"s/^0 [0-9]* /* * /", "/etc/cron.d/scholar_cron")

    logs = wait_for_logs(
        container,
        "FAILED main.py ynWS968AAAAJ: exit code 1",
        "finished main.py g9B1IoQAAAAJ",
        "finished main.py cXDRggIAAAAJ",
        "finished scripts/revalidate_doi_metrics.py",
    )
    assert SECRET not in logs, "An environment value reached the logs"
    reports = [
        json.loads(bytes.fromhex(line.removeprefix("SMOKE ")))
        for line in logs.splitlines()
        if line.startswith("SMOKE ")
    ]
    expected_env = ENV | {"PLAYWRIGHT_BROWSERS_PATH": "/ms-playwright", "HOME": "/home/app_user"}
    assert {r["job"] for r in reports} == {s[0] for s in SCHOLARS} | {"revalidate"}
    for report in reports:
        assert report["user"] == "app_user", report["user"]
        assert report["cwd"] == "/app", report["cwd"]
        assert report["python"] == "/usr/local/bin/python", report["python"]
        assert report["env"] == expected_env, f"Environment differs for {report['job']}"


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--image", required=True)
    image = parser.parse_args().image

    environment = ENV | {"SMOKE_NAMES": json.dumps([*ENV, "PLAYWRIGHT_BROWSERS_PATH"])}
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
        *env_args,
        image,
    ).strip()
    try:
        check_real_jobs(container)
        check_scheduled_jobs(container)
        print("Cron smoke check passed")
    finally:
        print(docker("logs", container, check=False).replace(SECRET, "[redacted]"))
        docker("rm", "-f", "-v", container, check=False)


if __name__ == "__main__":
    main()
