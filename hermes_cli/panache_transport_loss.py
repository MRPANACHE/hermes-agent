"""Een verbroken verbinding met de eigenaar is geen kaartcrash (K21).

De werker legt de oorzaak vast vóór hij stopt. Heeft de eigenaar voor dezelfde poging ook
``worker_lost`` geschreven, dan boekt de kaartverdeler die poging als onderbroken door de
omgeving: de kaart gaat terug in de rij zonder mislukking. De melding alleen is niet genoeg,
anders telt een eigenaar die weg blijft nooit en start de kaart eindeloos opnieuw.
"""
from __future__ import annotations

import os
from pathlib import Path

EVENT = "owner_transport_lost"


def record_owner_transport_loss(board_db, params: dict) -> None:
    """Called by the worker client for its own, still current claim only."""
    from hermes_cli import kanban_db as kb
    from hermes_cli.kanban_db_connect import connect_closing

    with connect_closing(Path(board_db)) as conn, kb.write_txn(conn):
        row = conn.execute("SELECT current_run_id, claim_lock, worker_pid FROM tasks WHERE id=?",
                           (params["task_id"],)).fetchone()
        if row and tuple(row) == (params["run_id"], params["claim_lock"], os.getpid()):
            kb._append_event(conn, params["task_id"], EVENT,
                             {"reason": "owner_unreachable", "claim_lock": params["claim_lock"],
                              "run_id": params["run_id"]}, run_id=params["run_id"])


def mark_transport_loss(conn, task_id: str, claim_lock: str, dead) -> None:
    """Book a dead worker whose claim recorded the loss as interrupted by the host."""
    from hermes_cli.kanban_owner_recovery import _latest_run_event

    if dead.rate_limited or dead.terminal_provider:
        return
    lost = dead.event_payload.get("worker_lost") or {}
    note = _latest_run_event(conn, task_id, EVENT)
    if (lost.get("claim_lock") != claim_lock or note.get("claim_lock") != claim_lock
            or note.get("run_id") != lost.get("run_id")):
        return
    dead.event_payload["infrastructure"] = True
    dead.event_kind = "interrupted"
    dead.protocol_violation = False
