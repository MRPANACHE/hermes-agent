"""Administrative retirement must never masquerade as dependency completion."""
from pathlib import Path

import pytest

from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_connect as kbc
from hermes_cli.kanban_db_retire import retire_scheduled_task
from hermes_cli.kanban_workflow import DEFAULT_WORKFLOW


@pytest.fixture
def board(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / ".hermes"))
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    kb.init_db()
    with kbc.connect_closing() as conn:
        yield conn


def test_retirement_keeps_parent_gate_and_history(board):
    parent = kb.create_task(board, title="parent", assignee="otto")
    child = kb.create_task(board, title="child", parents=[parent], assignee="mara")
    assert kb.schedule_task(board, parent, reason="await measurement")
    assert retire_scheduled_task(board, parent, actor="otto", reason="administratively obsolete")
    assert kb.get_task(board, parent).status == "expired"
    assert kb.get_task(board, child).status == "todo"
    assert kb.unsatisfied_parents(board, child) == [(parent, "expired")]
    kb.recompute_ready(board)
    assert kb.get_task(board, child).status == "todo"
    assert not kb.archive_task(board, parent)
    assert not DEFAULT_WORKFLOW.can_move("expired", "archived")
    event = board.execute("SELECT payload FROM task_events WHERE task_id = ? AND kind = 'expired'", (parent,)).fetchone()
    assert 'administratively obsolete' in event["payload"]
    assert not retire_scheduled_task(board, parent, actor="otto", reason="again")


def test_retirement_refuses_live_worker_and_blank_reason(board, monkeypatch):
    parent = kb.create_task(board, title="parent", assignee="otto")
    assert kb.schedule_task(board, parent, reason="await measurement")
    with pytest.raises(ValueError):
        retire_scheduled_task(board, parent, actor="otto", reason=" ")
    board.execute("UPDATE task_events SET payload = ? WHERE task_id = ? AND kind = 'scheduled'", ('{"worker_pid": 12345}', parent))
    monkeypatch.setattr(kb, "_pid_alive", lambda pid: True)
    assert not retire_scheduled_task(board, parent, actor="otto", reason="obsolete")
    assert kb.get_task(board, parent).status == "scheduled"
