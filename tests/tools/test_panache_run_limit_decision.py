"""The whole route: budget spent, claim refused, the supervisor comments, the same claim succeeds."""

import json
from unittest.mock import patch

import pytest

from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_connect as kbc
from hermes_cli.config import atomic_config_replace
from tools import kanban_tools


@pytest.fixture
def board(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    monkeypatch.setenv("HERMES_KANBAN_HOME", str(tmp_path))
    monkeypatch.setenv("HERMES_KANBAN_DB", str(tmp_path / "board.db"))
    for name in ("HERMES_KANBAN_TASK", "HERMES_KANBAN_RUN_ID", "HERMES_KANBAN_CLAIM_LOCK"):
        monkeypatch.delenv(name, raising=False)
    atomic_config_replace(tmp_path / "config.yaml", {"kanban": {"hard_run_limits": True, "daily_run_hours": 1}})
    conn = kbc.connect()
    yield conn
    conn.close()


def as_profile(monkeypatch, name):
    monkeypatch.setattr(kanban_tools, "_persisted_identity", lambda: name)


def comment(tid, body):
    return json.loads(kanban_tools._handle_comment({"task_id": tid, "body": body}))


NOW = 1793876400  # a fixed midday, so the spent hours never straddle midnight


def spend_the_day():
    ledger = kb.kanban_home() / "kanban" / "session-usage.jsonl"
    ledger.parent.mkdir(parents=True, exist_ok=True)
    ledger.write_text(json.dumps({"profile": "owner", "started_at": NOW - 7200, "ended_at": NOW}) + "\n")


def claim(conn, tid):
    with patch("hermes_cli.kanban_db.time.time", return_value=NOW):
        return kb.claim_task(conn, tid)


def decision(conn, tid):
    created = next(e.id for e in kb.list_events(conn, tid) if e.kind == "created")
    return {"schema": "mrpanache.run-limit-decision.v1", "task_id": tid, "origin_event_id": created,
            "run_ids": [], "kind": "classification", "work_class": "incident_work",
            "reason": "assessed", "evidence_refs": ["oos://cases/one"]}


def events(conn, tid, kind):
    return [e for e in kb.list_events(conn, tid) if e.kind == kind]


def test_supervisor_comment_unblocks_the_refused_card(board, monkeypatch):
    spend_the_day()
    tid = kb.create_task(board, title="urgent", assignee="owner")
    assert claim(board, tid) is None
    value = decision(board, tid)
    as_profile(monkeypatch, "mara")
    result = comment(tid, json.dumps(value))
    [event] = events(board, tid, "run_limit_decision")
    # Exactly the payload that readers of other releases on this board require.
    assert event.payload == {"author": "mara", "via": "kanban_comment",
                             "comment_id": result["comment_id"], "decision": value}
    assert json.loads(kb.list_comments(board, tid)[-1].body) == value
    assert claim(board, tid) is not None
    assert events(board, tid, "limit_hit")[-1].payload["action"] == "exception_allowed"


@pytest.mark.parametrize("author,changes,error", [
    ("owner", {}, "run_limit_supervisor_required"),
    ("mara", {"origin_event_id": 0}, "run_limit_decision_binding_invalid"),
])
def test_a_refused_decision_leaves_nothing_behind(board, monkeypatch, author, changes, error):
    tid = kb.create_task(board, title="card", assignee="owner")
    as_profile(monkeypatch, author)
    result = comment(tid, json.dumps({**decision(board, tid), **changes}))
    assert error in result["error"]
    assert kb.list_comments(board, tid) == []
    assert events(board, tid, "run_limit_decision") == []


def test_ordinary_comments_stay_ordinary(board, monkeypatch):
    tid = kb.create_task(board, title="card", assignee="owner")
    as_profile(monkeypatch, "owner")
    assert comment(tid, '{"note": "not a decision"}')["comment_id"]
    assert comment(tid, "plain text")["comment_id"]
    assert events(board, tid, "run_limit_decision") == []
