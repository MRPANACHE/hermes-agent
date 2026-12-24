"""Task retirement and hard deletion, preserving unsatisfied retirement edges."""
from __future__ import annotations

import json
import sqlite3


def retire_scheduled_task(conn: sqlite3.Connection, task_id: str, *, actor: str, reason: str) -> bool:
    """Retire a settled scheduled task without claiming its work succeeded."""
    from hermes_cli import kanban_db as kb

    if not actor.strip() or not reason.strip():
        raise ValueError("actor and reason are required")
    with kb.write_txn(conn):
        row = conn.execute(
            "SELECT status, current_run_id, worker_pid FROM tasks WHERE id = ?", (task_id,),
        ).fetchone()
        if not row or row["status"] != "scheduled" or row["current_run_id"] is not None or row["worker_pid"]:
            return False
        if conn.execute(
            "SELECT 1 FROM task_runs WHERE task_id = ? AND ended_at IS NULL LIMIT 1", (task_id,),
        ).fetchone():
            return False
        event = conn.execute(
            "SELECT payload FROM task_events WHERE task_id = ? AND kind = 'scheduled' ORDER BY id DESC LIMIT 1",
            (task_id,),
        ).fetchone()
        if not event:
            return False
        try:
            payload = json.loads(event["payload"] or "{}")
        except (TypeError, ValueError):
            return False
        if not isinstance(payload, dict):
            return False
        pid = payload.get("worker_pid")
        if pid is not None and (type(pid) is not int or kb._pid_alive(pid)):
            return False
        if conn.execute(
            "SELECT 1 FROM task_links l JOIN tasks t ON t.id = l.child_id "
            "WHERE l.parent_id = ? AND t.status IN ('ready', 'running') LIMIT 1", (task_id,),
        ).fetchone():
            return False
        changed = conn.execute(
            "UPDATE tasks SET status = 'expired' WHERE id = ? AND status = 'scheduled'",
            (task_id,),
        ).rowcount
        if changed != 1:
            return False
        kb._append_event(conn, task_id, "expired", {"actor": actor.strip(), "reason": reason.strip()})
    return True


def _delete_task_relations(conn: sqlite3.Connection, task_id: str) -> None:
    """Delete every row referencing ``task_id`` (schema has no ON DELETE CASCADE)."""
    conn.execute("DELETE FROM task_links WHERE parent_id = ? OR child_id = ?", (task_id, task_id))
    for table in ("task_comments", "task_events", "task_runs", "kanban_notify_subs"):
        conn.execute(f"DELETE FROM {table} WHERE task_id = ?", (task_id,))


def delete_archived_task(conn: sqlite3.Connection, task_id: str) -> bool:
    """Hard-delete only archived tasks on the CLI's two-step deletion route."""
    from hermes_cli import kanban_db as kb

    with kb.write_txn(conn):
        if kb._task_status(conn, task_id) != "archived":
            return False
        _delete_task_relations(conn, task_id)
        cur = conn.execute("DELETE FROM tasks WHERE id = ?", (task_id,))
        return cur.rowcount == 1


def delete_task(conn: sqlite3.Connection, task_id: str) -> bool:
    """Hard-delete a non-expired task and its related rows; False when not found."""
    from hermes_cli import kanban_db as kb

    with kb.write_txn(conn):
        if kb._task_status(conn, task_id) == "expired":
            raise ValueError(f"cannot delete expired task {task_id}: retirement evidence and dependencies must remain")
        cur = conn.execute("DELETE FROM tasks WHERE id = ?", (task_id,))
        if cur.rowcount != 1:
            return False
        _delete_task_relations(conn, task_id)
    kb.recompute_ready(conn)
    return True
