"""The daily run-hour budget refuses new runs only when switched on, over every board and session."""

import json
from datetime import datetime
from unittest.mock import patch

import pytest

from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_connect as kbc
from hermes_cli.config import atomic_config_replace
from hermes_cli.kanban_db_run_limits import (
    DECISION_SCHEMA, daily_usage, day_window, execution_runs, validate_supervisor_decision,
)

NOON = int(datetime.fromisoformat("2026-11-05T12:00:00+01:00").timestamp())
NOW = day_window(NOON)["start"] + 22 * 3600
HOUR = 3600


def configure(**kanban):
    atomic_config_replace(kb.kanban_home() / "config.yaml", {"kanban": kanban})


@pytest.fixture
def board(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    monkeypatch.setenv("HERMES_KANBAN_HOME", str(tmp_path))
    monkeypatch.setenv("HERMES_KANBAN_DB", str(tmp_path / "board.db"))
    configure(hard_run_limits=True)
    conn = kbc.connect()
    yield conn
    conn.close()


def spent(conn, hours, assignee="owner", *, end=NOW):
    """A finished run of ``hours`` that really started a worker."""
    tid = kb.create_task(conn, title="spent", assignee=assignee)
    with kb.write_txn(conn):
        run_id = conn.execute(
            "INSERT INTO task_runs(task_id,profile,status,claim_lock,started_at,ended_at) VALUES(?,?,'done','h:1',?,?)",
            (tid, assignee, end - int(hours * HOUR), end),
        ).lastrowid
        kb._append_event(conn, tid, "spawned", {"pid": 1}, run_id=run_id)
        conn.execute("UPDATE tasks SET status='done' WHERE id=?", (tid,))
    return tid, run_id


def claim(conn, tid, *, now=NOW, lane=kb.claim_task):
    with patch("hermes_cli.kanban_db.time.time", return_value=now):
        return lane(conn, tid)


def card(conn, assignee="owner"):
    return kb.create_task(conn, title="next", assignee=assignee)


def hits(conn, tid):
    return [e.payload for e in kb.list_events(conn, tid) if e.kind == "limit_hit"]


@pytest.mark.parametrize("kanban", [{}, {"hard_run_limits": False}, {"hard_run_limits": "true"}])
def test_no_limit_unless_switched_on(board, kanban):
    spent(board, 21)
    configure(daily_run_hours=1, **kanban)
    tid = card(board)
    assert claim(board, tid) is not None
    assert hits(board, tid) == []


def test_switched_on_without_a_number_caps_at_twenty_hours(board):
    spent(board, 19)
    under = card(board)
    assert claim(board, under) is not None
    spent(board, 1)
    tid = card(board)
    assert claim(board, tid) is None
    assert claim(board, tid) is None
    assert kb.get_task(board, tid).status == "ready"
    [hit] = hits(board, tid)  # one record per day, not one per tick
    assert (hit["limit_key"], hit["threshold"], hit["action"]) == ("daily_run_hours", 20, "blocked_new_run")
    assert claim(board, tid, now=day_window(NOW)["end"]) is not None


def test_date_override_beats_the_standing_cap(board):
    configure(hard_run_limits=True, daily_run_hours=1, daily_run_hours_overrides={"2026-11-05": 30})
    spent(board, 2)
    assert claim(board, card(board)) is not None


def test_review_lane_shares_the_cap(board):
    tid = card(board)
    with kb.write_txn(board):
        board.execute("UPDATE tasks SET status='review' WHERE id=?", (tid,))
    spent(board, 20)
    assert claim(board, tid, lane=kb.claim_review_task) is None


def test_other_boards_and_sessions_spend_the_same_day(board):
    kb.create_board("other")
    other = kbc.connect(kb.boards_root() / "other" / "kanban.db")
    try:
        spent(other, 10)
    finally:
        other.close()
    ledger = kb.kanban_home() / "kanban" / "session-usage.jsonl"
    ledger.parent.mkdir(parents=True, exist_ok=True)
    ledger.write_text(json.dumps({"profile": "owner", "started_at": NOW - 10 * HOUR, "ended_at": NOW}) + "\n")
    assert daily_usage(board, NOW)["hours"] == 20
    assert claim(board, card(board)) is None
    ledger.write_text('{"profile":')
    with pytest.raises(ValueError):  # unreadable accounting never grants budget
        daily_usage(board, NOW)


def test_one_profile_cannot_spend_past_its_share(board):
    configure(hard_run_limits=True, daily_run_share_per_assignee={"greedy": 25, "owner": "half"})
    spent(board, 5, "greedy")
    greedy, owner = card(board, "greedy"), card(board)
    assert claim(board, greedy) is None
    assert hits(board, greedy)[0]["limit_key"] == "assignee_day_share"
    assert claim(board, owner) is not None


def test_a_lost_worker_stops_spending(board):
    tid, run_id = spent(board, 5)
    lost_at = NOW - 4 * HOUR
    with kb.write_txn(board):
        kb._append_event(board, tid, "worker_lost", {"claim_lock": "someone:else"}, run_id=run_id)
    assert daily_usage(board, NOW)["hours"] == 5
    with kb.write_txn(board):
        board.execute(
            "INSERT INTO task_events(task_id,run_id,kind,payload,created_at) VALUES(?,?,'worker_lost',?,?)",
            (tid, run_id, json.dumps({"claim_lock": "h:1"}), lost_at),
        )
    assert daily_usage(board, NOW)["hours"] == 1


def decision(conn, tid, work_class="incident_work", **changes):
    created = next(e.id for e in kb.list_events(conn, tid) if e.kind == "created")
    return {"schema": DECISION_SCHEMA, "task_id": tid, "origin_event_id": created,
            "run_ids": [r["id"] for r in execution_runs(conn, task_id=tid)], "kind": "classification",
            "work_class": work_class, "reason": "assessed", "evidence_refs": ["oos://cases/one"], **changes}


def post(conn, tid, value, *, author="mara", body=None):
    """What the comment tool stores: the comment plus the event that names it."""
    comment_id = kb.add_comment(conn, tid, author, body or json.dumps(value))
    with kb.write_txn(conn):
        kb._append_event(conn, tid, "run_limit_decision", {
            "author": author, "via": "kanban_comment", "comment_id": comment_id, "decision": value})


@pytest.mark.parametrize("forged", [{"author": "owner"}, {"body": "{}"}])
def test_only_the_supervisors_own_comment_lets_a_card_through(board, forged):
    spent(board, 20)
    tid = card(board)
    post(board, tid, decision(board, tid), **forged)
    assert claim(board, tid) is None


def test_supervisor_classification_lets_one_card_through_until_withdrawn(board):
    spent(board, 20)
    tid, neighbour = card(board), card(board)
    post(board, tid, decision(board, tid))
    assert claim(board, neighbour) is None
    assert claim(board, tid) is not None
    assert hits(board, tid)[0]["action"] == "exception_allowed"
    assert kb.block_task(board, tid, kind="needs_input", reason="pause")
    assert kb.unblock_task(board, tid)
    post(board, tid, decision(board, tid, "regular_work"))
    assert claim(board, tid) is None


@pytest.mark.parametrize("changes", [
    {"task_id": "t_other"}, {"origin_event_id": 0}, {"run_ids": [999]}, {"reason": " "},
    {"evidence_refs": []}, {"evidence_refs": ["https://example.org"]}, {"work_class": "noor_day_work"},
    {"kind": "new_series"}, {"extra": 1},
])
def test_a_decision_must_be_bound_to_this_card_and_its_runs(board, changes):
    tid = card(board)
    with pytest.raises(ValueError, match="run_limit_decision_binding_invalid"):
        validate_supervisor_decision(board, tid, decision(board, tid, **changes))
