"""Bounded T05.41: local release metadata, without publication or remote checks."""

from __future__ import annotations

import ast
import json
import os
from pathlib import Path
import shutil
import runpy
import subprocess
import sys

import pytest

try:
    import tomllib
except ModuleNotFoundError:  # Python 3.10, already supplied by the test toolchain
    import tomli as tomllib


ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture
def release_tree(tmp_path: Path) -> Path:
    (tmp_path / "agentogami").mkdir()
    for filename in ("pyproject.toml", "CHANGELOG.md", "agentogami/_version.py"):
        shutil.copyfile(ROOT / filename, tmp_path / filename)
    (tmp_path / "publication.json").write_text(json.dumps({
        "channel": "git-tags", "complete": True, "tags": ["baseline-pre-refactor"],
    }), encoding="utf-8")
    return tmp_path


def run_release_check(tree: Path, *, tag: str = "v0.2.0", day: str = "2026-12-31") -> subprocess.CompletedProcess[str]:
    return subprocess.run([
        sys.executable, "-I", "-S", str(ROOT / "scripts/check_release.py"),
        "--root", str(tree), "--tag", tag, "--date", day,
        "--publication-evidence", str(tree / "publication.json"),
    ], capture_output=True, text=True, timeout=20, env={**os.environ, "PYTHONUTF8": "1"})


def test_version_single_source_matches_changelog() -> None:
    manifest = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    assert "version" not in manifest["project"], "project.version duplicates the authoritative version"
    assert manifest["project"]["dynamic"] == ["version"]
    assert manifest["tool"]["setuptools"]["dynamic"]["version"] == {
        "attr": "agentogami._version.__version__",
    }
    values = ast.parse((ROOT / "agentogami/_version.py").read_text(encoding="utf-8"))
    assignments = [node for node in values.body if isinstance(node, ast.Assign)]
    assert len(assignments) == 1
    assert ast.literal_eval(assignments[0].value) == "0.2.0"
    import agentogami

    assert agentogami.__version__ == "0.2.0"
    changelog = (ROOT / "CHANGELOG.md").read_text(encoding="utf-8")
    assert changelog.count("## [0.2.0] - 2026-12-31") == 1
    released, snapshot = changelog.split("## [0.1.0] - 2026-10-15")
    assert "not a published release" in snapshot and "not a published release" not in released


def test_changelog_names_the_0030_maintenance_stop() -> None:
    """The release that carries 0030 names the stop, the command and the missing rollback."""
    changelog = (ROOT / "CHANGELOG.md").read_text(encoding="utf-8")
    entry = changelog.split("## [0.1.0] - 2026-10-15", 1)[1]
    for needle in ("0030", "maintenance stop", "agentogami migrate --contract", "0029", "no rollback"):
        assert needle in entry, needle


def test_release_offline_check_accepts_matching_local_metadata_without_importing_runtime(release_tree: Path) -> None:
    # No __init__ or runtime is present. -S also excludes installed dependencies.
    result = run_release_check(release_tree)
    assert result.returncode == 0, result.stderr
    assert "v0.2.0" in result.stdout
    assert "remote freshness unverified" in result.stdout


@pytest.mark.parametrize("tag", ["v0.1.0", "v0.3.0", "0.2.0", "v00.2.0", "v0.2.0\n", "v0.2.0-rc.1"])
def test_release_offline_check_refuses_nonmatching_exact_stable_tag(release_tree: Path, tag: str) -> None:
    result = run_release_check(release_tree, tag=tag)
    assert result.returncode == 1
    assert result.stderr.startswith("Release refused:")
    assert "tag" in result.stderr.lower()
    assert not result.stdout


@pytest.mark.parametrize("version", ["00.2.0", "0.2", "0.2.0rc1", "0.2.0+build", "٠.2.0", "0.2.0\n"])
def test_release_offline_check_refuses_noncanonical_version_source(release_tree: Path, version: str) -> None:
    (release_tree / "agentogami/_version.py").write_bytes(f"__version__ = {version!r}\n".encode("utf-8"))
    result = run_release_check(release_tree)
    assert result.returncode == 1
    assert result.stderr.startswith("Release refused:")
    assert "version" in result.stderr.lower()
    assert not result.stdout


@pytest.mark.parametrize("changelog", [
    "# Changelog\n\n## [Unreleased]\n\n- Pending.\n",
    "# Changelog\n\n## [0.2.1] - 2026-12-31\n\n- Wrong version.\n",
    "# Changelog\n\n## [0.2.0]\n\n- Missing date.\n",
    "# Changelog\n\n## [0.2.0] - 2026-02-30\n\n- Invalid date.\n",
    "# Changelog\n\n## [0.2.0] - 2026-1-15\n\n- Noncanonical date.\n",
    "# Changelog\n\n## [0.2.0] - 2026-12-30\n\n- Wrong date.\n",
    "# Changelog\n\n## [0.2.0] - 2026-12-31\n\n",
    "# Changelog\n\n## [0.2.0] - 2026-12-31\n- One.\n\n## [0.2.0] - 2026-12-30\n- Two.\n",
    "# Changelog\n\n## [0.2.0] - 2026-12-31\n- Current.\n\n## [00.0.1] - 2026-12-30\n- Invalid version.\n",
])
def test_release_offline_check_refuses_missing_invalid_or_duplicate_dated_entries(release_tree: Path, changelog: str) -> None:
    (release_tree / "CHANGELOG.md").write_bytes(changelog.encode("utf-8"))
    result = run_release_check(release_tree)
    assert result.returncode == 1
    assert result.stderr.startswith("Release refused:")
    assert "changelog" in result.stderr.lower()
    assert not result.stdout


@pytest.mark.parametrize("day", ["2026-02-30", "20261015", "2026-12-31\n"])
def test_release_offline_check_refuses_invalid_expected_date(release_tree: Path, day: str) -> None:
    result = run_release_check(release_tree, day=day)
    assert result.returncode == 1
    assert result.stderr.startswith("Release refused:")
    assert "date" in result.stderr.lower()


@pytest.mark.parametrize("evidence", [
    None, "{", "null", "[]", "{}",
    '{"channel":"git-tags","complete":false,"tags":[]}',
    '{"channel":"git-tags","complete":1,"tags":[]}',
    '{"channel":"git-tags","complete":"true","tags":[]}',
    '{"channel":"unknown","complete":true,"tags":[]}',
    '{"channel":"git-tags","complete":true,"tags":null}',
    '{"channel":"git-tags","complete":true,"tags":[null]}',
    '{"channel":"git-tags","complete":true,"tags":[""]}',
    '{"channel":"git-tags","complete":true,"tags":["v0.2.0\\n"]}',
    '{"channel":"git-tags","complete":true,"tags":["v0.0.1","v0.0.1"]}',
    '{"channel":"git-tags","complete":false,"complete":true,"tags":[]}',
    '{"channel":"git-tags","complete":true,"tags":["v0.2.0"],"tags":[]}',
])
def test_release_offline_check_refuses_unverifiable_publication_evidence(release_tree: Path, evidence: str | None) -> None:
    path = release_tree / "publication.json"
    if evidence is None:
        path.unlink()
    else:
        path.write_bytes(evidence.encode("utf-8"))
    result = run_release_check(release_tree)
    assert result.returncode == 1
    assert result.stderr.startswith("Release refused:")
    assert "publication evidence" in result.stderr.lower()
    assert not result.stdout


def test_release_offline_check_refuses_already_published_version(release_tree: Path) -> None:
    (release_tree / "publication.json").write_bytes(b'{"channel":"git-tags","complete":true,"tags":["v0.2.0"]}')
    result = run_release_check(release_tree)
    assert result.returncode == 1
    assert result.stderr.startswith("Release refused:")
    assert "already published" in result.stderr
    assert not result.stdout


def test_release_setuptools_reads_literal_version_without_runtime_import(release_tree: Path) -> None:
    (release_tree / "agentogami/__init__.py").write_bytes(b'raise AssertionError("runtime must not be imported for metadata")\n')
    result = subprocess.run([
        sys.executable, "-I", "-c",
        "from setuptools.config.pyprojecttoml import read_configuration; "
        "import sys; "
        "config = read_configuration(sys.argv[1]); "
        "assert config['project']['version'] == '0.2.0'",
        str(release_tree / "pyproject.toml"),
    ], capture_output=True, text=True, timeout=20)
    assert result.returncode == 0, result.stderr


@pytest.mark.parametrize("invalid_tag", [
    "v0.1.0^{}", "v0.1.0..bad", "v0.1.0\x00", "v0.1.0\x01", "v0.1.0\x7f",
    "v0.1.0@{bad", "v0.1.0~1", "v0.1.0:bad", "v0.1.0?", "v0.1.0*", "v0.1.0[bad",
    "v0.1.0\\bad", ".hidden", "v0.1.0.lock", "v0.1.0.", "releases//old", "/v0.1.0", "v0.1.0/",
])
def test_release_snapshot_rejects_malformed_git_tag_names(release_tree: Path, invalid_tag: str) -> None:
    (release_tree / "publication.json").write_bytes(json.dumps({
        "channel": "git-tags", "complete": True, "tags": [invalid_tag],
    }).encode("utf-8"))
    result = run_release_check(release_tree)
    assert result.returncode == 1
    assert result.stderr.startswith("Release refused:")
    assert "publication evidence" in result.stderr.lower()
    assert not result.stdout


def test_release_snapshot_accepts_valid_git_tag_names(release_tree: Path) -> None:
    (release_tree / "publication.json").write_bytes(json.dumps({
        "channel": "git-tags", "complete": True,
        "tags": ["baseline-pre-refactor", "release/v0.0.1", "v0.0.2+build.3", "release@old", "-legacy", "v0.0.3\u00a0"],
    }).encode("utf-8"))
    result = run_release_check(release_tree)
    assert result.returncode == 0, result.stderr
    assert "remote freshness unverified" in result.stdout


@pytest.mark.parametrize("failure", [FileNotFoundError("git unavailable"), subprocess.TimeoutExpired("git", 5)])
def test_release_snapshot_refuses_unavailable_git_tag_verifier(
    release_tree: Path, monkeypatch: pytest.MonkeyPatch, failure: Exception,
) -> None:
    checker = runpy.run_path(str(ROOT / "scripts/check_release.py"))

    def unavailable(*args: object, **kwargs: object) -> None:
        raise failure

    monkeypatch.setattr(subprocess, "run", unavailable)
    with pytest.raises(ValueError, match="Publication evidence"):
        checker["require_unpublished"](release_tree / "publication.json", "v0.2.0")


@pytest.mark.parametrize("missing", ["CHANGELOG.md", "agentogami/_version.py"])
def test_release_offline_check_names_only_the_class_of_an_os_error_never_a_path(release_tree: Path, missing: str) -> None:
    # The dry run forwards this line into a CI log: an OSError message carries the local path, so only its class is printed.
    (release_tree / missing).unlink()
    result = run_release_check(release_tree)
    assert result.returncode == 1
    assert result.stderr == "Release refused: FileNotFoundError\n"
    assert str(release_tree) not in result.stderr and not result.stdout
