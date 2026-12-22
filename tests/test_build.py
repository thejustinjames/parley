import json
import re
import tomllib
from pathlib import Path

from fastapi.testclient import TestClient

from parley import __version__, build
from parley.api import create_app
from parley.lab import Lab

ROOT = Path(__file__).resolve().parents[1]


def test_package_and_pyproject_versions_agree():
    assert tomllib.loads((ROOT / "pyproject.toml").read_text())["project"]["version"] == __version__


def test_build_file_wins_over_git(tmp_path, monkeypatch):
    f = tmp_path / "_build.json"
    f.write_text(json.dumps({"commit": "abcdef1234567890", "committed_at": "2026-11-23T10:00:00+00:00", "dirty": False}))
    monkeypatch.setattr(build, "BUILD_FILE", f)
    build.build_info.cache_clear()
    try:
        b = build.build_info()
        assert (b["commit"], b["short"], b["source"], b["version"]) == ("abcdef1234567890", "abcdef1", "build file", __version__)
        assert build.build_label() == f"v{__version__} · abcdef1"
    finally:
        build.build_info.cache_clear()


def test_without_build_file_or_git_the_commit_is_unknown(tmp_path, monkeypatch):
    monkeypatch.setattr(build, "BUILD_FILE", tmp_path / "missing.json")
    monkeypatch.setattr(build, "_git", lambda *a: None)
    build.build_info.cache_clear()
    try:
        assert build.build_info()["commit"] is None
        assert build.build_label() == f"v{__version__}"
    finally:
        build.build_info.cache_clear()


def test_health_reports_the_build_without_a_token(lab):
    d = TestClient(create_app(Lab(lab.db, lab.objects, lab.registry))).get("/api/health").json()
    assert d["build"]["version"] == __version__
    assert re.match(rf"v{re.escape(__version__)}( · [0-9a-f]{{7}}(\+dirty)?)?$", d["build_label"])
