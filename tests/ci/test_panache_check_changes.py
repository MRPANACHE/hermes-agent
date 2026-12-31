"""panache/check_changes.py: a change no register names turns the check red."""

import importlib.util
import json
import subprocess
from pathlib import Path

import pytest

_SCRIPT = Path(__file__).resolve().parents[2] / "panache" / "check_changes.py"
_spec = importlib.util.spec_from_file_location("panache_check_changes", _SCRIPT)
check_changes = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(check_changes)


def _git(repo, *args):
    return subprocess.run(
        ["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@example.com",
         "-c", "commit.gpgsign=false", "-c", "core.hooksPath=/dev/null", *args],
        check=True, capture_output=True, text=True).stdout.strip()


def _write(repo, path, text):
    target = repo / path
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(text, encoding="utf-8")


def _register(repo, files, **overrides):
    data = {"id": "X1", "title": "a change", "why": "a reason", "files": files, "tests": [], "until": None}
    _write(repo, "panache/changes/X1.json", json.dumps({**data, **overrides}))


@pytest.fixture
def release(tmp_path):
    """A repository holding one release commit; ``(repo, commit)``."""
    _git(tmp_path, "init", "-q")
    _write(tmp_path, "upstream.py", "value = 1\n")
    _write(tmp_path, "other.py", "value = 1\n")
    _git(tmp_path, "add", "-A")
    _git(tmp_path, "commit", "-qm", "release")
    return tmp_path, _git(tmp_path, "rev-parse", "HEAD")


def _run(release, capsys):
    repo, base = release
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "ours")
    status = check_changes.main(["--repo", str(repo), "--base", base])
    return status, capsys.readouterr().out


def test_registered_change_and_own_ci_files_pass(release, capsys):
    repo = release[0]
    _write(repo, "upstream.py", "value = 2\n")
    _write(repo, ".github/workflows/panache-ci.yaml", "name: ci\n")
    _write(repo, "panache/note.txt", "ours\n")
    _register(repo, ["upstream.py"])

    status, out = _run(release, capsys)

    assert (status, "0 errors, 0 warnings" in out) == (0, True), out


@pytest.mark.parametrize("path", ["upstream.py", "added.py", ".github/workflows/other.yaml"])
def test_unregistered_change_is_red(release, capsys, path):
    repo = release[0]
    _write(repo, "other.py", "value = 2\n")
    _register(repo, ["other.py"])
    _write(repo, path, "value = 3\n")

    status, out = _run(release, capsys)

    assert status == 1
    assert f"::error::{path} differs from the release" in out


def test_unregistered_removal_is_red(release, capsys):
    repo = release[0]
    (repo / "upstream.py").unlink()

    status, out = _run(release, capsys)

    assert status == 1
    assert "::error::upstream.py differs from the release" in out


@pytest.mark.parametrize("files, overrides, message", [
    (["gone.py"], {}, "names a file that does not exist: gone.py"),
    ([], {"extra": 1}, "needs exactly these keys"),
    ([], {"id": "X2"}, "id must equal the file name"),
    ([], {"why": ""}, "title and why must be non-empty"),
    ("upstream.py", {}, "files and tests must be lists"),
    ([], {"until": 3}, "until must be null or text"),
])
def test_bad_register_is_red(release, capsys, files, overrides, message):
    _register(release[0], files, **overrides)

    status, out = _run(release, capsys)

    assert status == 1
    assert message in out


def test_listed_file_that_matches_the_release_only_warns(release, capsys):
    _register(release[0], ["upstream.py"])

    status, out = _run(release, capsys)

    assert status == 0
    assert "::warning::upstream.py is registered but no longer differs" in out
