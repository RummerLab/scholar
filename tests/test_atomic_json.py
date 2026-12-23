"""Shared JSON files must never be observable half written."""

import json
import os
import stat

import pytest

from src import crossref, output, scholar_citations
from src.atomic_json import write_json_atomic


def _fail(*args, **kwargs):
    raise OSError("disk full")


def test_writes_json_with_umask_permissions_and_no_leftovers(tmp_path):
    path = tmp_path / "a.json"
    umask = os.umask(0o022)
    try:
        write_json_atomic(path, {"a": 1})
    finally:
        os.umask(umask)
    assert json.loads(path.read_text()) == {"a": 1}
    assert stat.S_IMODE(path.stat().st_mode) == 0o644
    assert os.listdir(tmp_path) == ["a.json"]


def test_keeps_the_mode_of_an_existing_file(tmp_path):
    path = tmp_path / "a.json"
    path.write_text("{}")
    path.chmod(0o664)
    write_json_atomic(path, {"a": 2})
    assert stat.S_IMODE(path.stat().st_mode) == 0o664


def test_temporary_file_is_beside_the_target_and_not_listed_as_json(tmp_path, monkeypatch):
    seen = []
    real_replace = os.replace

    def spy(src, dst):
        seen.append(os.fspath(src))
        real_replace(src, dst)

    monkeypatch.setattr(os, "replace", spy)
    write_json_atomic(tmp_path / "a.json", {})
    assert os.path.dirname(seen[0]) == str(tmp_path)
    assert not seen[0].endswith(".json")


@pytest.mark.parametrize("error", [OSError, KeyboardInterrupt])
def test_interrupted_write_keeps_old_file_and_cleans_up(tmp_path, monkeypatch, error):
    path = tmp_path / "a.json"
    path.write_text('{"old": true}')

    def boom(src, dst):
        raise error

    monkeypatch.setattr(os, "replace", boom)
    with pytest.raises(error):
        write_json_atomic(path, {"new": True})
    assert path.read_text() == '{"old": true}'
    assert os.listdir(tmp_path) == ["a.json"]


def test_unserialisable_data_keeps_old_file(tmp_path):
    path = tmp_path / "a.json"
    path.write_text('{"old": true}')
    with pytest.raises(TypeError):
        output.save_author({"name": object()}, path)
    assert path.read_text() == '{"old": true}'
    assert os.listdir(tmp_path) == ["a.json"]


def test_doi_cache_writers_keep_old_entry_on_failure(tmp_path, monkeypatch):
    monkeypatch.setattr(scholar_citations, "CACHE_DIR", str(tmp_path))
    scholar_citations._write_cache("10.1234/x", "scholar", {"found": True, "citations": 3})
    (path,) = tmp_path.iterdir()
    before = path.read_text()
    monkeypatch.setattr(os, "replace", _fail)

    scholar_citations._write_cache("10.1234/x", "scholar", {"found": True, "citations": 4})
    assert scholar_citations.touch_scholar_cache("10.1234/x") is False

    assert path.read_text() == before
    assert os.listdir(tmp_path) == [path.name]


def test_title_cache_keeps_old_file_on_failure(tmp_path, monkeypatch):
    path = tmp_path / "titles.json"
    path.write_text('{"old": "10.1234/x"}')
    monkeypatch.setattr(crossref, "_title_cache_file", lambda: path)
    monkeypatch.setattr(crossref, "_crossref_title_cache", {"new": "10.1234/y"})
    monkeypatch.setattr(os, "replace", _fail)

    crossref._save_title_cache()

    assert path.read_text() == '{"old": "10.1234/x"}'
    assert os.listdir(tmp_path) == [path.name]
