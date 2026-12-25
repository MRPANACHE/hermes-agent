"""An unreadable board is reported as unreadable, never as empty."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

import pytest

from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_connect as kbc
from hermes_cli.kanban import kanban_command
from hermes_cli.kanban_parser import build_parser

_GARBAGE = b"not a sqlite database: secret-content " * 8


@pytest.fixture
def boards(tmp_path, monkeypatch):
    """One healthy (1 task), one empty, one without DB and one corrupt board."""
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    for var in ("HERMES_KANBAN_DB", "HERMES_KANBAN_HOME", "HERMES_KANBAN_BOARD"):
        monkeypatch.delenv(var, raising=False)
    kb._INITIALIZED_PATHS.clear()
    for slug in ("broken", "empty", "healthy", "missing"):
        kb.create_board(slug)
    with kbc.connect_closing(board="healthy") as conn:
        kb.create_task(conn, title="t1", assignee="dev")
    paths = {slug: kb.kanban_db_path(board=slug) for slug in ("broken", "missing")}
    for path in paths.values():
        for sidecar in ("-wal", "-shm"):
            Path(f"{path}{sidecar}").unlink(missing_ok=True)
    paths["missing"].unlink()
    paths["broken"].write_bytes(_GARBAGE)
    # Otherwise connect() skips the header check for a path it already opened.
    kb._INITIALIZED_PATHS.clear()
    return paths


def _run(capsys, *argv: str) -> str:
    root = argparse.ArgumentParser()
    build_parser(root.add_subparsers())
    assert kanban_command(root.parse_args(["kanban", "boards", *argv])) == 0
    return capsys.readouterr().out


def _assert_untouched(boards) -> None:
    assert boards["broken"].read_bytes() == _GARBAGE
    assert not boards["missing"].exists()


def test_list_json_separates_unreadable_from_empty(boards, capsys):
    listed = {b["slug"]: b for b in json.loads(_run(capsys, "list", "--json"))}

    got = {slug: (listed[slug]["counts"], listed[slug]["total"], listed[slug]["unreadable"])
           for slug in ("broken", "empty", "healthy", "missing")}
    assert got == {
        "broken": ({}, None, "DatabaseError"),
        "empty": ({}, 0, None),
        "healthy": ({"ready": 1}, 1, None),
        "missing": ({}, 0, None),
    }
    assert {slug for slug, b in listed.items() if b["missing"] and slug in got} == {"missing"}
    _assert_untouched(boards)


def test_list_text_marks_only_the_unreadable_board(boards, capsys):
    out = _run(capsys, "list")
    rows = {line.split()[0]: line for line in out.splitlines() if line.strip()}

    assert rows["broken"].endswith("(unreadable: DatabaseError)")
    assert rows["empty"].endswith("(empty)")
    assert rows["missing"].endswith("(no database yet)")
    assert rows["healthy"].endswith("ready=1")
    assert "secret-content" not in out
    _assert_untouched(boards)


@pytest.mark.parametrize("slug, total, reason, text", [
    ("broken", None, "DatabaseError", "unreadable (DatabaseError)"),
    ("empty", 0, None, "0 total"),
    ("missing", 0, None, "no database yet"),
])
def test_show_current_board(boards, capsys, slug, total, reason, text):
    kb.set_current_board(slug)

    shown = json.loads(_run(capsys, "show", "--json"))
    assert (shown["slug"], shown["total"], shown["unreadable"]) == (slug, total, reason)
    assert shown["missing"] is (slug == "missing")
    assert f"Tasks:        {text}\n" in _run(capsys, "show")
    _assert_untouched(boards)


def _listed(capsys) -> dict:
    return {b["slug"]: b for b in json.loads(_run(capsys, "list", "--json"))}


def test_valid_header_with_broken_pages_is_unreadable(boards, capsys):
    path = kb.kanban_db_path(board="healthy")
    for sidecar in ("-wal", "-shm"):
        Path(f"{path}{sidecar}").unlink(missing_ok=True)
    data = path.read_bytes()
    page = int.from_bytes(data[16:18], "big")
    assert len(data) > page
    damaged = data[:page] + b"\xff" * (len(data) - page)
    path.write_bytes(damaged)
    kb._INITIALIZED_PATHS.clear()

    listed = _listed(capsys)

    got = listed["healthy"]
    assert (got["total"], got["unreadable"], got["missing"]) == (None, "KanbanDbCorruptError", False)
    assert listed["empty"]["unreadable"] is None
    assert path.read_bytes() == damaged


@pytest.mark.skipif(sys.platform == "win32", reason="symlinks need extra privileges on Windows")
def test_dangling_symlink_is_unreadable_not_missing(boards, capsys, tmp_path):
    target = tmp_path / "gone.db"
    boards["missing"].symlink_to(target)

    got = _listed(capsys)["missing"]

    assert (got["total"], got["unreadable"], got["missing"]) == (None, "FileNotFoundError", False)
    assert not target.exists()


def test_archived_board_does_not_promise_a_database(boards, capsys):
    kb.remove_board("empty")

    rows = {line.split()[0]: line for line in _run(capsys, "list", "--all").splitlines() if line.strip()}

    assert rows["empty"].endswith("(no database)")
