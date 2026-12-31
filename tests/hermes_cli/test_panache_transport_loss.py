"""K21: losing the connection to the owner is not a card crash."""
from __future__ import annotations

import json
import os

import pytest

from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_respawn_guard as guard
from hermes_cli.panache_transport_loss import record_owner_transport_loss
from tests.hermes_cli.test_kanban_managed_worker_loss import NOW, board  # noqa: F401  (fixture)
from tests.hermes_cli.test_kanban_worker_owner_wait import _owner


def _note(board, tid, run_id, *, claim=None):
    board.event(tid, run_id, "owner_transport_lost", {
        "reason": "owner_unreachable", "claim_lock": claim or board.state(tid)["claim_lock"],
        "run_id": run_id}, NOW - 97)
    board.conn.commit()


def test_transport_loss_requeues_without_counting_a_failure(board):
    run_id = board.running("t_transport", worker_lost="EOFError")
    _note(board, "t_transport", run_id)
    board.tick(failure_limit=1)
    task, run = board.state("t_transport"), board.run(run_id)
    assert task["status"] == "ready"
    assert task["consecutive_failures"] == 0
    assert run["outcome"] == "interrupted"
    assert json.loads(run["metadata"])["infrastructure"] is True
    assert not board.conn.execute("SELECT 1 FROM task_events WHERE kind='gave_up'").fetchone()
    # Spaced like a refused spawn: no new worker against the same silent owner right away.
    assert guard.check_respawn_guard(board.conn, "t_transport") == "infrastructure_cooldown"


def test_a_note_of_another_claim_exempts_nothing(board):
    run_id = board.running("t_crash", worker_lost="managed_worker_failed")
    _note(board, "t_crash", run_id, claim="foreign:123")
    board.tick()
    assert board.run(run_id)["outcome"] == "crashed"
    assert board.state("t_crash")["consecutive_failures"] == 1


def test_the_note_alone_still_counts_so_a_gone_owner_cannot_restart_a_card_forever(board):
    run_id = board.running("t_gone", worker_lost=None)
    _note(board, "t_gone", run_id)
    board.tick()
    assert board.run(run_id)["outcome"] == "crashed"
    assert board.state("t_gone")["consecutive_failures"] == 1


def test_only_the_claiming_worker_records_the_loss(board):
    run_id = board.running("t_writer")
    params = {"task_id": "t_writer", "run_id": run_id, "claim_lock": board.state("t_writer")["claim_lock"]}
    record_owner_transport_loss(kb.kanban_db_path(), params)
    assert not board.conn.execute("SELECT 1 FROM task_events WHERE kind='owner_transport_lost'").fetchone()
    board.conn.execute("UPDATE tasks SET worker_pid=? WHERE id='t_writer'", (os.getpid(),))
    board.conn.commit()
    record_owner_transport_loss(kb.kanban_db_path(), params)
    stored = board.conn.execute("SELECT payload FROM task_events WHERE kind='owner_transport_lost'").fetchone()
    assert json.loads(stored[0]) == {"reason": "owner_unreachable", "run_id": run_id,
                                     "claim_lock": params["claim_lock"]}


@pytest.mark.asyncio
async def test_a_worker_that_gives_up_on_a_silent_owner_records_why(board, monkeypatch):
    from hermes_cli import gateway_client, kanban_worker_client as client

    run_id = board.running("t_timeout", worker_pid=os.getpid())
    params = {"task_id": "t_timeout", "run_id": run_id, "claim_lock": board.state("t_timeout")["claim_lock"]}
    monkeypatch.setattr(gateway_client, "connect_gateway", _owner(["starting"], []))
    monkeypatch.setattr(client, "OWNER_WAIT_S", 0)
    monkeypatch.delenv("HERMES_TUI_GATEWAY_URL", raising=False)
    with pytest.raises(gateway_client.GatewayClientError, match="Kanban owner silent"):
        await client.run(params, kb.kanban_db_path())
    assert board.conn.execute("SELECT 1 FROM task_events WHERE kind='owner_transport_lost'").fetchone()
