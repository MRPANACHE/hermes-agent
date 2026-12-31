"""Our parks keep their own wake contract next to the upstream deadline timer."""

import os
import time

from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_connect as kbc
from hermes_cli.kanban_db_schedule import backfill_scheduled_deadlines, wake_due_scheduled

PAST = "SCHEDULED_UNTIL=2020-01-01T00:00:00+00:00 wait"


def _task(conn, title):
    return kb.create_task(conn, title=title, assignee="otto")


def _row(conn, tid):
    return conn.execute("SELECT status, scheduled_until FROM tasks WHERE id = ?", (tid,)).fetchone()


def test_worker_park_and_old_fork_park_never_arm_from_the_reason(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    with kbc.connect_closing() as conn:
        tool = _task(conn, "tool park")
        assert kb.schedule_task(conn, tool, reason=PAST, arm_marker=False)
        assert _row(conn, tool)["scheduled_until"] is None
        backfill_scheduled_deadlines(conn)
        assert _row(conn, tool)["scheduled_until"] is None


def test_deadline_waits_for_live_worker_and_returns_review_to_review(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    with kbc.connect_closing() as conn:
        live, review = _task(conn, "live"), _task(conn, "review")
        conn.execute("UPDATE tasks SET worker_pid = ? WHERE id = ?", (os.getpid(), live))
        conn.execute("UPDATE tasks SET status = 'review' WHERE id = ?", (review,))
        for tid in (live, review):
            assert kb.schedule_task(conn, tid, reason=PAST)
        with kb.write_txn(conn):
            assert wake_due_scheduled(conn, int(time.time())) == 1
        assert _row(conn, live)["status"] == "scheduled"
        assert _row(conn, review)["status"] == "review"


def test_unreadable_park_receipt_does_not_break_the_tick(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    with kbc.connect_closing() as conn:
        ids = [_task(conn, "null"), _task(conn, "garbage"), _task(conn, "text pid")]
        for tid, payload in zip(ids, ("null", "{broken", '{"worker_pid": "x"}')):
            assert kb.schedule_task(conn, tid, reason=PAST)
            conn.execute("UPDATE task_events SET payload = ? WHERE task_id = ? AND kind = 'scheduled'", (payload, tid))
        with kb.write_txn(conn):
            assert wake_due_scheduled(conn, int(time.time())) == 3


def test_parent_gated_review_park_keeps_its_review_phase(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    with kbc.connect_closing() as conn:
        parent, child = _task(conn, "parent"), _task(conn, "child")
        conn.execute("UPDATE tasks SET status = 'review' WHERE id = ?", (child,))
        assert kb.schedule_task(conn, child, reason=PAST)
        kb.link_tasks(conn, parent, child)
        with kb.write_txn(conn):
            wake_due_scheduled(conn, int(time.time()))
        assert _row(conn, child)["status"] == "todo"
        assert kb._resume_status_from_events(conn, child) == "review"
