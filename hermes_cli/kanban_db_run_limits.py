"""Daily run-hour budget for new Kanban runs, and the supervisor's way through it.

Active only with ``kanban.hard_run_limits: true`` in the dispatcher's config. A running worker is never
stopped; a card that is refused simply stays ``ready``/``review`` until the budget allows it again.
The supervisor profile ``mara`` can let one card through by posting a typed decision as a card comment.
"""

from __future__ import annotations

import functools
import json
import os
import sqlite3
from datetime import datetime, time, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

# Wire format shared with dispatchers and workers of other releases on the same board: do not rename.
DECISION_SCHEMA = "mrpanache.run-limit-decision.v1"
DECISION_KEYS = {"schema", "task_id", "origin_event_id", "run_ids", "kind", "reason", "evidence_refs", "work_class"}
DEFAULT_DAY_HOURS = 20


def day_window(now: int, timezone: str = "Europe/Amsterdam") -> dict:
    zone = ZoneInfo(timezone)
    day = datetime.fromtimestamp(now, zone).date()
    start = datetime.combine(day, time.min, zone)
    end = datetime.combine(day + timedelta(days=1), time.min, zone)
    return {"timezone": timezone, "local_date": day.isoformat(),
            "window_start": start.isoformat(), "window_end": end.isoformat(),
            "start": int(start.timestamp()), "end": int(end.timestamp())}


def day_budget_hours(config: dict, date: str) -> int:
    """The date's override, else the standing cap, else the default: never "no cap"."""
    overrides = config.get("daily_run_hours_overrides")
    override = overrides.get(date) if isinstance(overrides, dict) else None
    for value in (override, config.get("daily_run_hours")):
        if type(value) is int and value > 0:
            return value
    return DEFAULT_DAY_HOURS


def execution_runs(conn, *, task_id=None):
    """Runs that really started a worker. A run whose worker was lost stops counting at that moment."""
    where = "WHERE r.task_id=? " if task_id is not None else ""
    return conn.execute(
        "SELECT r.*, MIN(e.id) AS spawn_event_id, "
        "(SELECT MIN(w.created_at) FROM task_events w WHERE w.task_id=r.task_id AND w.run_id=r.id "
        "AND w.kind='worker_lost' AND w.created_at>=r.started_at "
        "AND json_extract(w.payload,'$.claim_lock')=r.claim_lock) AS worker_lost_at FROM task_runs r "
        "JOIN task_events e ON e.task_id=r.task_id AND e.run_id=r.id AND e.kind='spawned' "
        + where + "GROUP BY r.id ORDER BY r.id",
        (task_id,) if task_id is not None else (),
    ).fetchall()


def _overlap(start, end, now, window) -> int:
    return max(0, min(now, window["end"], end if end is not None else now) - max(window["start"], start))


def _runtime_seconds(conn, now, window, assignee=None):
    rows = execution_runs(conn)
    if assignee is not None:
        own = {r[0] for r in conn.execute("SELECT id FROM tasks WHERE assignee=?", (assignee,))}
        rows = [row for row in rows if row["task_id"] in own]
    return sum(_overlap(row["started_at"], min((t for t in (row["ended_at"], row["worker_lost_at"])
                                                if t is not None), default=None), now, window)
               for row in rows)


def _session_runtime_seconds(path, now, window, assignee=None):
    """Turns run outside cards, one JSON line each. Missing is empty; unreadable refuses the claim."""
    try:
        stream = path.open(encoding="utf-8")
    except FileNotFoundError:
        return 0
    with stream:
        rows = [json.loads(line) for line in stream]
    return sum(_overlap(row["started_at"], row["ended_at"], now, window)
               for row in rows if assignee is None or row["profile"] == assignee)


def daily_usage(conn, now: int, assignee: str | None = None) -> dict:
    """Today's runtime over every board (archived too), whatever board the caller is pinned to."""
    from hermes_cli import kanban_db as kb

    window = day_window(now)
    own = next((row[2] for row in conn.execute("PRAGMA database_list") if row[1] == "main"), "")
    seen = set()
    if own:
        info = Path(own).stat()
        seen.add((info.st_dev, info.st_ino))
    seconds = _runtime_seconds(conn, now, window, assignee)
    accounted = [own or ":memory:"]
    paths = [kb.kanban_home() / "kanban.db"]
    pin = os.environ.get("HERMES_KANBAN_DB", "").strip()
    if pin:
        paths.append(Path(pin).expanduser())
    paths.extend(kb.boards_root() / entry["slug"] / "kanban.db"
                 for entry in kb.list_boards(include_archived=True) if entry["slug"] != kb.DEFAULT_BOARD)
    archive = kb.boards_root() / "_archived"
    if archive.exists():
        paths.extend(sorted(archive.glob("*/kanban.db")))
    for path in paths:
        if not path.exists():
            continue
        info = path.stat()
        identity = (info.st_dev, info.st_ino)
        if identity in seen:
            continue
        seen.add(identity)
        other = sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)
        other.row_factory = sqlite3.Row
        try:
            seconds += _runtime_seconds(other, now, window, assignee)
            accounted.append(str(path.resolve()))
        finally:
            other.close()
    ledger = kb.kanban_home() / "kanban" / "session-usage.jsonl"
    session_seconds = _session_runtime_seconds(ledger, now, window, assignee)
    seconds += session_seconds
    return {**window, "runtime_seconds": seconds, "hours": seconds / 3600,
            "accounting_scope": "shared_boards", "accounted_boards": accounted,
            "session_runtime_seconds": session_seconds, "session_usage_ledger": str(ledger)}


def _payload(raw):
    try:
        value = json.loads(raw or "{}")
    except (ValueError, TypeError):
        return {}
    return value if isinstance(value, dict) else {}


def validate_supervisor_decision(conn, task_id, decision, *, before_event_id=None):
    """Bind a decision to this card and to exactly the runs it had when the supervisor judged it."""
    def require(ok):
        if not ok:
            raise ValueError("run_limit_decision_binding_invalid")
    require(isinstance(decision, dict) and set(decision) == DECISION_KEYS)
    require(decision["schema"] == DECISION_SCHEMA and decision["kind"] == "classification"
            and decision["task_id"] == task_id)
    origin = conn.execute("SELECT id FROM task_events WHERE task_id=? AND kind='created' ORDER BY id LIMIT 1",
                          (task_id,)).fetchone()
    require(origin is not None and type(decision["origin_event_id"]) is int
            and decision["origin_event_id"] == origin["id"])
    runs = [r["id"] for r in execution_runs(conn, task_id=task_id)
            if before_event_id is None or r["spawn_event_id"] < before_event_id]
    require(isinstance(decision["run_ids"], list) and all(type(x) is int for x in decision["run_ids"])
            and decision["run_ids"] == runs)
    require(isinstance(decision["reason"], str) and 0 < len(decision["reason"].strip()) <= 1000)
    refs = decision["evidence_refs"]
    require(isinstance(refs, list) and 0 < len(refs) <= 20 and
            all(isinstance(x, str) and 0 < len(x) <= 500 and x.startswith(("oos://", "hermes://")) for x in refs))
    require(decision["work_class"] in ("regular_work", "incident_work", "noor_day_work"))
    if decision["work_class"] == "noor_day_work":
        require(conn.execute("SELECT assignee FROM tasks WHERE id=?", (task_id,)).fetchone()[0] == "noor")
    return decision


def supervisor_decisions(conn, task_id):
    """Valid decisions in event order. A plain comment or a claimed author name grants nothing: the
    event is stamped only by the comment tool, and must still match that exact comment."""
    rows = conn.execute(
        "SELECT e.id,e.payload,c.body,c.author FROM task_events e "
        "JOIN task_comments c ON c.task_id=e.task_id "
        "AND c.id=json_extract(e.payload,'$.comment_id') "
        "WHERE e.task_id=? AND e.kind='run_limit_decision' ORDER BY e.id", (task_id,))
    for row in rows.fetchall():
        payload = _payload(row["payload"])
        decision = payload.get("decision")
        if (row["author"] != "mara" or payload.get("author") != "mara"
                or payload.get("via") != "kanban_comment" or _payload(row["body"]) != decision):
            continue
        try:
            validate_supervisor_decision(conn, task_id, decision, before_event_id=row["id"])
        except ValueError:
            continue
        yield row["id"], decision


def _exception(conn, task_id):
    """The latest decision, unless it classes the card as regular work again."""
    result = None
    for event_id, decision in supervisor_decisions(conn, task_id):
        result = {"event_id": event_id, **decision}
    return result if result and result["work_class"] != "regular_work" else None


def _record_hit(conn, task_id, payload):
    from hermes_cli.kanban_db import _append_event
    existing = conn.execute("SELECT payload FROM task_events WHERE task_id=? AND kind='limit_hit'",
                            (task_id,)).fetchall()
    if not any(_payload(r["payload"]).get("episode_key") == payload["episode_key"] for r in existing):
        _append_event(conn, task_id, "limit_hit", payload)


def _hit(limit_key, usage, task_id, exception, episode, observed, threshold) -> dict:
    return {"limit_key": limit_key, "observed": observed, "threshold": threshold, "unit": "hours",
            **{k: usage[k] for k in ("timezone", "local_date", "window_start", "window_end")},
            "accounting_scope": usage["accounting_scope"], "board_count": len(usage["accounted_boards"]),
            "episode_key": f"{episode}:{usage['local_date']}:{task_id}:{exception['event_id'] if exception else 0}"}


def run_limited(claim):
    """Wrap the board's claim: a claim the budget refuses opens no run."""
    @functools.wraps(claim)
    def limited(conn, task_id: str, source_status: str, lock: str, expires: int, now: int, **options):
        if not enforce_run_limits(conn, task_id, source_status, now):
            return None
        return claim(conn, task_id, source_status, lock, expires, now, **options)
    return limited


def enforce_run_limits(conn, task_id: str, source_status: str, now: int) -> bool:
    """False refuses this claim. Runs inside the claim's write transaction.

    ``daily_run_hours`` caps the fleet; ``daily_run_share_per_assignee`` maps a profile to a percent
    of that budget. An invalid entry neither raises nor removes a cap.
    """
    from hermes_cli.config import load_config_readonly

    config = (load_config_readonly() or {}).get("kanban", {})
    if config.get("hard_run_limits", False) is not True:
        return True
    task = conn.execute("SELECT status,claim_lock,assignee FROM tasks WHERE id=?", (task_id,)).fetchone()
    if not task or task["status"] != source_status or task["claim_lock"] is not None:
        return False
    hits = []
    usage = daily_usage(conn, now)
    budget = day_budget_hours(config, usage["local_date"])
    exception = _exception(conn, task_id)
    if usage["runtime_seconds"] >= budget * 3600:
        hits.append(_hit("daily_run_hours", usage, task_id, exception, "day", usage["hours"], budget))
    shares = config.get("daily_run_share_per_assignee")
    assignee = task["assignee"]
    share = shares.get(assignee) if isinstance(shares, dict) and assignee else None
    if type(share) is int and 0 < share < 100:
        own = daily_usage(conn, now, assignee)
        threshold = budget * share / 100
        if own["runtime_seconds"] >= threshold * 3600:
            hits.append({**_hit("assignee_day_share", own, task_id, exception, "share", own["hours"], threshold),
                         "assignee": assignee, "share_percent": share})
    for hit in hits:
        allowed = ({"action": "exception_allowed", "exception_reason": exception["reason"],
                    "exception_class": exception["work_class"], "exception_event_id": exception["event_id"],
                    "evidence_refs": exception["evidence_refs"]} if exception else {"action": "blocked_new_run"})
        _record_hit(conn, task_id, {**hit, **allowed, "enforced": True})
    return exception is not None or not hits


def add_comment(kb, conn, task_id: str, author: str, body: str) -> int:
    """The comment tool's write. A run-limit decision is accepted from the supervisor only, is checked
    before it is stored, and gets the event that the claim reads, in the same transaction."""
    decision = _payload(body)
    if decision.get("schema") != DECISION_SCHEMA:
        return kb.add_comment(conn, task_id, author=author, body=body)
    if author != "mara":
        raise ValueError("run_limit_supervisor_required")
    with kb.write_txn(conn, allow_nested=True):
        validate_supervisor_decision(conn, task_id, decision)
        comment_id = kb.add_comment(conn, task_id, author=author, body=body)
        kb._append_event(conn, task_id, "run_limit_decision", {
            "author": author, "via": "kanban_comment", "comment_id": comment_id, "decision": decision})
    return comment_id
