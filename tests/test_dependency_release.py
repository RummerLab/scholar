"""Offline release-policy tests; never resolve packages or create releases."""

import re
from pathlib import Path

import pytest

from scripts.dependency_release import (
    LOCKS,
    check,
    direct_problems,
    frontend_graph,
    graph_problems,
    lock_graph,
    locked_versions,
    next_version,
    upgrade_constraints,
)


def test_hash_only_changes_do_not_release():
    before = "requests==2.34.2 \\\n    --hash=sha256:old\n"
    after = before.replace("old", "new")
    assert lock_graph(before) == lock_graph(after)


def test_transitive_and_platform_changes_release():
    before = "requests==2.34.2\nurllib3==2.8.0 ; sys_platform == 'linux'\n"
    assert lock_graph(before) != lock_graph(before.replace("2.8.0", "2.8.1"))
    assert lock_graph(before) != lock_graph(before.replace("linux", "win32"))


def test_constraints_prevent_major_bumps_and_downgrades():
    content = "Flask==3.1.3\nalpha==0.15.2\ntorch==2.11.0+cpu ; sys_platform == 'linux'\n"
    constraints = upgrade_constraints(content)
    assert "flask>=3.1.3,<4\n" in constraints
    assert "alpha>=0.15.2,<0.16\n" in constraints
    assert "torch>=2.11.0,<3 ; sys_platform == 'linux'\n" in constraints


def test_constraints_follow_direct_requirement_floor_past_lock_band():
    lock = "apify-fingerprint-datapoints==0.15.0\nflask==3.1.3\n"
    requirements = "apify_fingerprint_datapoints>=0.16.0,<0.17\nflask>=3.1.3\n"
    constraints = upgrade_constraints(lock, requirements=requirements)
    assert "apify-fingerprint-datapoints>=0.16.0,<0.17\n" in constraints
    assert "flask>=3.1.3,<4\n" in constraints


def test_constraints_keep_marker_pins_when_direct_floor_stays_in_band():
    lock = (
        "pdfplumber==0.11.10 ; python_full_version < '3.11'\n"
        "pdfplumber==0.11.11 ; python_full_version >= '3.11'\n"
    )
    requirements = "pdfplumber>=0.11.11\n"
    constraints = upgrade_constraints(lock, requirements=requirements)
    assert "pdfplumber>=0.11.10,<0.12 ; python_full_version < '3.11'\n" in constraints
    assert "pdfplumber>=0.11.11,<0.12 ; python_full_version >= '3.11'\n" in constraints


def test_constraints_follow_requirement_includes(tmp_path):
    (tmp_path / "requirements.txt").write_text("apify_fingerprint_datapoints>=0.16.0,<0.17\n")
    lock = "apify-fingerprint-datapoints==0.15.0\nruff==0.17.3\n"
    requirements = "-r requirements.txt\nruff>=0.17.6,<0.18\n"
    constraints = upgrade_constraints(lock, requirements=requirements, root=tmp_path)
    assert "apify-fingerprint-datapoints>=0.16.0,<0.17\n" in constraints
    # In-band direct floors stay at the lock version; --upgrade can still move up.
    assert "ruff>=0.17.3,<0.18\n" in constraints


def test_development_only_frontend_updates_do_not_release():
    project = {
        "dependencies": {"react": {"version": "18.3.1"}},
        "devDependencies": {"vite": {"version": "8.1.0"}},
    }
    before = frontend_graph([project])
    project["devDependencies"]["vite"]["version"] = "8.1.1"
    assert frontend_graph([project]) == before


def test_frontend_transitive_updates_release():
    project = {
        "dependencies": {
            "react": {"version": "18.3.1", "dependencies": {"scheduler": {"version": "0.23.0"}}}
        }
    }
    before = frontend_graph([project])
    project["dependencies"]["react"]["dependencies"]["scheduler"]["version"] = "0.23.1"
    assert frontend_graph([project]) != before


def test_version_uses_latest_stable_tag():
    assert next_version("1.2.1", ["v1.2.2", "v2.0.0-rc.1", "notes"]) == "1.2.3"
    assert next_version("0.1.0", ["v1.0.1"]) == "1.0.2"


def test_single_component_calendar_versions():
    assert (
        upgrade_constraints("openai-whisper==20250625\n") == "openai-whisper>=20250625,<20250626\n"
    )


def test_updater_enforces_age_and_production_only_release(tmp_path, monkeypatch):
    import json

    from scripts import dependency_release

    (tmp_path / ".github").mkdir()
    (tmp_path / ".github/dependency-policy.json").write_text(json.dumps({"python": "3.12"}))
    (tmp_path / "requirements.txt").write_text("requests>=2.34.2\n")
    (tmp_path / "requirements-dev.txt").write_text("-r requirements.txt\nruff>=0.17.3,<0.18\n")
    (tmp_path / "requirements.lock").write_text("requests==2.34.2\n")
    (tmp_path / "requirements-dev.lock").write_text("requests==2.34.2\nruff==0.17.3\n")
    result = tmp_path / "outputs"
    monkeypatch.setenv("GITHUB_OUTPUT", str(result))
    calls = []

    def fake_resolver(*command, cwd=None, capture=False):
        calls.append(command)
        assert command[command.index("--exclude-newer") + 1] == "3d"
        assert "--generate-hashes" in command
        assert "--prerelease" in command
        if "requirements-dev.txt" in command:
            (tmp_path / "requirements-dev.lock").write_text("requests==2.34.2\nruff==0.17.4\n")

    monkeypatch.setattr(dependency_release, "run", fake_resolver)
    dependency_release.update(tmp_path)
    assert len(calls) == 2
    assert result.read_text() == "changed=true\nrelease=false\n"


def test_runtime_transitive_update_releases(tmp_path, monkeypatch):
    import json

    from scripts import dependency_release

    (tmp_path / ".github").mkdir()
    (tmp_path / ".github/dependency-policy.json").write_text(json.dumps({"python": "3.12"}))
    (tmp_path / "requirements.txt").write_text("requests>=2.34.2\n")
    (tmp_path / "requirements-dev.txt").write_text("-r requirements.txt\n")
    old = "requests==2.34.2\nurllib3==2.8.0\n"
    (tmp_path / "requirements.lock").write_text(old)
    (tmp_path / "requirements-dev.lock").write_text(old)
    result = tmp_path / "outputs"
    monkeypatch.setenv("GITHUB_OUTPUT", str(result))

    def fake_resolver(*command, cwd=None, capture=False):
        name = command[command.index("--output-file") + 1]
        (tmp_path / name).write_text(old.replace("2.8.0", "2.8.1"))

    monkeypatch.setattr(dependency_release, "run", fake_resolver)
    dependency_release.update(tmp_path)
    assert result.read_text() == "changed=true\nrelease=true\n"


ROOT = Path(__file__).resolve().parents[1]


def repository_copy(tmp_path, name, package, replacement):
    """Copy the dependency files, replacing one package's line.

    Matching by name keeps these tests passing when a real floor changes.
    """
    for filename in ("requirements.txt", "requirements-dev.txt", *(lock for lock, _ in LOCKS)):
        content = (ROOT / filename).read_text()
        if filename == name:
            content, count = re.subn(
                rf"^{package}(?=[<>=!~\[]).*$", replacement, content, flags=re.MULTILINE
            )
            assert count == 1
        (tmp_path / filename).write_text(content)
    return tmp_path


def test_current_locks_satisfy_the_requirements():
    assert direct_problems(ROOT) == []


def test_floor_above_the_locked_version_fails(tmp_path):
    # The change Dependabot proposed in #169.
    root = repository_copy(tmp_path, "requirements.txt", "bibtexparser", "bibtexparser>=2.1.0,<3")
    problems = direct_problems(root)
    assert [problem.split(":")[0] for problem in problems] == [lock for lock, _ in LOCKS]
    assert all("does not satisfy bibtexparser" in problem for problem in problems)
    with pytest.raises(SystemExit, match="dependency_release.py update"):
        check(root)


def test_floor_raised_to_the_locked_version_passes(tmp_path):
    version = locked_versions(ROOT / "requirements.lock")["flask"]
    root = repository_copy(tmp_path, "requirements.txt", "flask", f"flask>={version}")
    assert direct_problems(root) == []


def test_package_missing_from_a_lock_fails(tmp_path):
    root = repository_copy(tmp_path, "requirements.lock", "flask", "not-flask==0")
    assert any("requirements.lock: flask>=" in problem for problem in direct_problems(root))


def write_graph(tmp_path, requirement, pins):
    (tmp_path / "requirements.txt").write_text(f"{requirement}\n")
    (tmp_path / "requirements-dev.txt").write_text("-r requirements.txt\n")
    for lock, _ in LOCKS:
        (tmp_path / lock).write_text("".join(f"{name}==1.0\n" for name in pins))


DISTRIBUTIONS = {
    "web": ("1.0", ["core>=1", 'proxy; extra == "socks"'], ["socks"]),
    "core": ("1.0", [], []),
    "proxy": ("1.0", [], []),
}


@pytest.mark.parametrize(
    ("requirement", "pins", "expected"),
    [
        ("web", ["web", "core"], None),
        ("web[socks]", ["web", "core", "proxy"], None),
        ("web[socks]", ["web", "core"], "proxy is required but missing"),
        ("web[other]", ["web", "core"], "no extra named other"),
        ("core", ["web", "core"], "web is locked but nothing requires it"),
    ],
    ids=["current", "extra_locked", "extra_added", "unknown_extra", "package_removed"],
)
def test_graph_check(tmp_path, requirement, pins, expected):
    write_graph(tmp_path, requirement, pins)
    problems = graph_problems(tmp_path, DISTRIBUTIONS.get)
    if expected is None:
        assert problems == []
    else:
        assert any(expected in problem for problem in problems)
