"""Offline tests for the cron container's job runner and crontab."""

import os
from pathlib import Path

import pytest

pytest.importorskip("fcntl", reason="the cron job runner only runs on Linux")

from scripts import cron_job  # noqa: E402

CRONTAB = Path(__file__).resolve().parent.parent / "scripts" / "scholar.cron"


def test_parse_environ_keeps_awkward_values():
    proxies = "h:1|u s|p\"a'ss;*@=|\nh2:2|u|p"
    raw = f"SOCKS5_PROXIES={proxies}\0EMPTY=\0".encode()

    assert cron_job.parse_environ(raw) == {"SOCKS5_PROXIES": proxies, "EMPTY": ""}


def test_failed_command_does_not_stop_the_others(tmp_path, capsys):
    (tmp_path / "fail.py").write_text("raise SystemExit(3)", encoding="utf-8")
    (tmp_path / "ok.py").write_text("open('ran', 'w').close()", encoding="utf-8")

    code = cron_job.run_commands([["fail.py"], ["ok.py"]], cwd=tmp_path)

    assert code == 1
    assert (tmp_path / "ran").exists()
    assert "FAILED fail.py: exit code 3" in capsys.readouterr().out


def test_lock_is_refused_while_a_job_holds_it(tmp_path):
    path = tmp_path / "lock"
    with path.open("w") as first, path.open("w") as second:
        assert cron_job.acquire_lock(first, 0)
        assert not cron_job.acquire_lock(second, 0)


def test_give_to_user_does_not_follow_symlinks(tmp_path, monkeypatch):
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "secret").touch()
    volume = tmp_path / "volume"
    volume.mkdir()
    (volume / "data").touch()
    (volume / "link").symlink_to(outside)
    changed = []
    monkeypatch.setattr(
        os, "chown", lambda name, *_, **options: changed.append((name, options["follow_symlinks"]))
    )

    cron_job.give_to_user(str(volume), os.getuid() + 1, os.getgid())

    assert sorted(changed) == [(".", False), ("data", False), ("link", False)]


def test_crontab_runs_every_job_as_root_with_an_absolute_interpreter():
    lines = CRONTAB.read_text(encoding="utf-8").splitlines()
    jobs = [line.split() for line in lines if line and not line.startswith("#")]

    assert [(job[:5], job[5], job[6]) for job in jobs] == [
        (["0", "0", "*", "*", "*"], "root", "/usr/local/bin/python"),
        (["0", "2", "*", "*", "*"], "root", "/usr/local/bin/python"),
    ]
    assert [job[10] for job in jobs] == list(cron_job.JOBS)
