"""Re-fold split display generations by the recomputed display key, without holding the writer for the whole chat.

A compaction archives rows and never deletes them, so a long chat's history only grows, and folding it means a key
(a hash of the body) per row. :func:`check_display_keys` does that reading on a pooled reader before the write.
Inside the write, :func:`reconcile_display_orders` then visits only the rows whose slot can change. A row that keeps
its own slot and shares neither its key nor its uid with another shown row folds onto nothing, and nothing folds
onto it. The original of a carried message is not shown (its copy replaced it), so past tails cost nothing again.

The reader's SQLite data version fences the precheck against intervening commits, including edits to rows
whose display key was already NULL. Raw keys are folded only against the visibility in the write itself.
"""

from __future__ import annotations

import json
import sqlite3
from contextlib import closing
from typing import Any, Callable, Iterable, NamedTuple, TypeVar

from session_rules.turns import STEER_DISPLAY_KIND
from persistence.core.errors import StoreContention
from persistence.sqlite.conversation._store.sql_common import _id_chunks, _placeholders
from persistence.sqlite.conversation._store.uid_projection import UID_INDEX, has_uid_index

_KEY_COLUMNS = ("id", "role", "content", "timestamp", "tool_call_id", "tool_calls", "tool_name", "api_content",
                "display_kind", "display_metadata")
_COLUMNS = ", ".join((*_KEY_COLUMNS, "display_order", "display_identity", "message_uid", "absorbed_message_uids",
                      "_compressed_summary", "active", "compacted"))
_RECONCILE_COLUMNS = ", ".join(("id", "display_order", "display_identity", "message_uid", "absorbed_message_uids",
                                "_compressed_summary", "active", "compacted"))
_VISIBLE_SQL = "(active = 1 OR compacted = 1)"
# A removed steer row gets its identity again too (its slot is never read): one stored before the
# steer sidecar was keyed holds the prompt's identity, which the removed-row reads compare by.
_WALKED_SQL = f"(active = 1 OR compacted = 1 OR display_kind = '{STEER_DISPLAY_KIND}')"
_IDENTITY_INDEX = "idx_messages_display_identity"
_CHECK_PAGE = 128
_CHECK_PAGE_BYTES = 1 << 20
_PACKED_COLUMNS = (*_KEY_COLUMNS, "display_identity", "absorbed_message_uids", "message_uid", "_compressed_summary")
# One result row per page. SQLite gives up the GIL at every row it returns, and beside a busy thread each return can
# wait a switch interval. ``%!.17g`` keeps every bit of the timestamp, which is part of the key. A page ends at 128
# rows or with the row that passes 1 MiB (``octet_length`` reads a row's header, not its body).
_BODY_BYTES_SQL = " + ".join(f"COALESCE(octet_length({column}), 0)" for column in ("content", "tool_calls", "api_content"))
_CHECK_SQL = (
    "SELECT json_group_array(json_array(" + ", ".join(
        "printf('%!.17g', timestamp)" if column == "timestamp" else
        f"CASE WHEN typeof({column}) = 'blob' THEN json_array(hex({column})) ELSE {column} END"
        for column in _PACKED_COLUMNS) + ")) "
    "FROM messages WHERE id IN (SELECT row_id FROM ("
    "SELECT row_id, SUM(size) OVER (ORDER BY row_id ROWS UNBOUNDED PRECEDING) - size AS before FROM ("
    f"SELECT id AS row_id, {_BODY_BYTES_SQL} AS size FROM messages INDEXED BY idx_messages_session_id "
    f"WHERE session_id = ? AND id > ? AND {_WALKED_SQL} ORDER BY id LIMIT {_CHECK_PAGE})) "
    f"WHERE before < {_CHECK_PAGE_BYTES})")
_PLAIN_CHECK_SQL = (f"SELECT {', '.join(_PACKED_COLUMNS)} FROM messages WHERE session_id = ? AND id > ? "
                    f"AND {_WALKED_SQL} ORDER BY id LIMIT {_CHECK_PAGE}")
T = TypeVar("T")


class DisplayCheck(NamedTuple):
    """Raw (not carrier-folded) display data from one validated read generation."""

    upto: int
    suspects: set[int]
    identities: dict[int, tuple[bytes, tuple[str, ...]]]
    reader: sqlite3.Connection
    version: int

    def validate(self) -> None:
        if self.reader.execute("PRAGMA data_version").fetchone()[0] != self.version:
            raise DisplayCheckStale("display rows may have changed after precheck")


class DisplayCheckStale(StoreContention):
    """The transcript changed after its display identities were checked outside the writer."""


def _check_pages(conn: sqlite3.Connection, session_id: str):
    # Older SQLite lacks octet_length; use ordinary result rows on that reader. Both forms preserve BLOBs.
    packed = sqlite3.sqlite_version_info >= (3, 43, 0)
    upto = 0
    while True:
        with closing(conn.execute(_CHECK_SQL if packed else _PLAIN_CHECK_SQL, (session_id, upto))) as cursor:
            values = json.loads(cursor.fetchone()[0]) if packed else cursor.fetchall()
        if not values:
            return
        for entry in values:
            row = dict(zip(_PACKED_COLUMNS, entry))
            if packed:
                row = {key: bytes.fromhex(value[0]) if isinstance(value, list) else value for key, value in row.items()}
                row["timestamp"] = float(row["timestamp"])
            upto = max(upto, row["id"])
            yield row


def check_display_keys(holder: Any, session_id: str, reader: sqlite3.Connection) -> DisplayCheck:
    """Read and hash old bodies before the write; each page releases its read transaction."""
    from persistence.sqlite.conversation._store.messages import (
        _display_dedupe_key, _display_identity, _restated_uids,
    )

    upto, suspects, identities = 0, set(), {}
    version = reader.execute("PRAGMA data_version").fetchone()[0]
    for row in _check_pages(reader, session_id):
        row_id = row["id"]
        upto = max(upto, row_id)
        key, restated = _display_identity(_display_dedupe_key(holder, row)), _restated_uids(row)
        identities[row_id] = (key, restated)
        if key != row["display_identity"] or row["_compressed_summary"] or restated:
            suspects.add(row_id)
    return DisplayCheck(upto, suspects, identities, reader, version)


def write_with_display_check(holder: Any, session_id: str, write: Callable[[DisplayCheck], T]) -> T:
    """Retry only a rolled-back stale snapshot, never by hashing the archive inside the writer."""
    for attempt in range(3):
        with holder._read_ctx(pooled_only=True, pooled_wait=True) as reader:
            # DELETE mode has no pool. The ordinary tracked read-only connection also works then;
            # neither it nor the pooled path keeps a read transaction open across BEGIN IMMEDIATE.
            try:
                if reader is not None and not reader.in_transaction:
                    return write(check_display_keys(holder, session_id, reader))
                with closing(holder._connect_read_only(2.0)) as dedicated:
                    return write(check_display_keys(holder, session_id, dedicated))
            except DisplayCheckStale:
                if attempt == 2:
                    raise
    raise AssertionError("unreachable display precheck retry")


def reconcile_display_orders(holder: Any, conn, session_id: str, check: DisplayCheck) -> None:
    """Give every row of *session_id* the slot and key of its first copy."""
    ids = _movable_ids(holder, conn, session_id, check) if has_uid_index(conn) else (
        row[0] for row in conn.execute(f"SELECT id FROM messages WHERE session_id = ? AND {_WALKED_SQL}", (session_id,)))
    pages = _checked_rows_by_id(conn, ids, check)
    _fold(holder, conn, session_id, pages, check)


def _checked_rows_by_id(conn, ids: Iterable[int], check: DisplayCheck) -> Iterable[Iterable[Any]]:
    old = sorted(row_id for row_id in ids if row_id <= check.upto)
    fresh = sorted(row_id for row_id in ids if row_id > check.upto)
    for columns, selected in ((_RECONCILE_COLUMNS, old), (_COLUMNS, fresh)):
        for chunk in _id_chunks(selected):
            yield conn.execute(f"SELECT {columns} FROM messages WHERE id IN ({_placeholders(chunk)}) AND {_WALKED_SQL} "
                               "ORDER BY id", chunk)


def _movable_ids(holder: Any, conn, session_id: str, check: DisplayCheck) -> set[int]:
    """The rows whose slot or key can change, plus every row they can fold onto."""
    from persistence.sqlite.conversation._store.identity import _uid_list

    def ids(sql: str, *params: Any) -> set[int]:
        return set(json.loads(conn.execute(f"SELECT json_group_array(id) FROM ({sql})", params).fetchone()[0]))

    def ids_in(index: str, column: str, values: Iterable[Any]) -> set[int]:
        return {row[0] for chunk in _id_chunks(values) for row in conn.execute(
            f"SELECT id FROM messages INDEXED BY {index} WHERE session_id = ? AND {column} IN ({_placeholders(chunk)}) "
            f"AND {column} IS NOT NULL AND {_VISIBLE_SQL}", (session_id, *chunk))}

    # New rows, rows whose key was cleared or never stored, and the ones the check named.
    rekeyed = ids("SELECT id FROM messages INDEXED BY idx_messages_session_id WHERE session_id = ? AND id > ?",
                  session_id, check.upto)
    rekeyed |= ids("SELECT id FROM messages INDEXED BY idx_messages_display_backfill WHERE session_id = ? "
                   f"AND (display_order IS NULL OR display_identity IS NULL) AND {_VISIBLE_SQL}", session_id)
    rekeyed.update(check.suspects)
    # Off its own slot, or sharing a key or a uid with another shown row. Both scans walk an index and read at most a
    # row's header, never its body.
    shared = ids("SELECT m.id FROM (SELECT display_identity AS shared FROM messages "
                 f"INDEXED BY {_IDENTITY_INDEX} WHERE session_id = ? AND display_identity IS NOT NULL AND {_VISIBLE_SQL} "
                 "GROUP BY display_identity HAVING COUNT(*) > 1 OR MAX(display_order != id)) "
                 f"CROSS JOIN messages m INDEXED BY {_IDENTITY_INDEX} ON m.session_id = ? "
                 "AND m.display_identity = shared AND (m.active = 1 OR m.compacted = 1)", session_id, session_id)
    # Rows taken back do not count: the original of every message a compaction ever carried has its copy's uid.
    copies = conn.execute(
        "SELECT json_group_array(json(copies)) FROM (SELECT json_group_array(m.id) AS copies FROM ("
        f"SELECT message_uid AS shared FROM messages INDEXED BY {UID_INDEX} "
        "WHERE session_id = ? AND message_uid IS NOT NULL GROUP BY message_uid HAVING COUNT(*) > 1) "
        f"CROSS JOIN messages m INDEXED BY {UID_INDEX} ON m.session_id = ? AND m.message_uid = shared "
        "AND (m.active = 1 OR m.compacted = 1) GROUP BY shared HAVING COUNT(*) > 1)", (session_id, session_id)).fetchone()[0]
    shared.update(row_id for group in json.loads(copies) for row_id in group)
    movable, pending = rekeyed | shared, rekeyed | shared
    # What those can fold onto: the first copy of a uid they carry, the owner of a slot they point at, and the
    # rows that already store the key they are about to get.
    while pending:
        uids: set[str] = set()
        slots: set[int] = set()
        keys: set[bytes] = set()
        for rows in _checked_rows_by_id(conn, pending, check):
            for row in rows:
                uids.update(uid for uid in (row["message_uid"], *_uid_list(row["absorbed_message_uids"])) if uid)
                if row["display_order"] is not None:
                    slots.add(row["display_order"])
                if row["id"] in rekeyed:
                    identity, _ = _raw_display_key(holder, row, check)
                    keys.add(identity)
        pending = (ids_in(UID_INDEX, "message_uid", uids) | ids_in(_IDENTITY_INDEX, "display_identity", keys)
                   | ids_in("idx_messages_session_id", "id", slots)) - movable
        movable |= pending
    return movable


def _raw_display_key(holder: Any, row, check: DisplayCheck):
    from persistence.sqlite.conversation._store.messages import _display_dedupe_key, _display_identity, _restated_uids

    if row["id"] <= check.upto:
        return check.identities[row["id"]]
    return _display_identity(_display_dedupe_key(holder, row)), _restated_uids(row)


def _fold(holder: Any, conn, session_id: str, pages: Iterable[Iterable[Any]], check: DisplayCheck) -> None:
    from persistence.sqlite.conversation._store.messages import _fold_summary_carrier

    first_id: dict[bytes, int] = {}
    uid_identity: dict[str, bytes] = {}  # message_uid -> its first copy's identity (the carrier rule)
    uid_slots: dict[tuple[str, bytes], int] = {}
    multiple = {r[0] for r in conn.execute(
        "SELECT message_uid FROM messages WHERE session_id = ? AND active = 1 AND message_uid IS NOT NULL "
        "GROUP BY message_uid HAVING COUNT(*) > 1", (session_id,))}
    owners: dict[int, str] = {}
    for rows in pages:
        updates = []
        for row in rows:
            row_id = row["id"]
            identity, restated = _raw_display_key(holder, row, check)
            if not row["active"] and not row["compacted"]:
                if identity != row["display_identity"]:
                    updates.append((row["display_order"], identity, row_id))
                continue
            identity = _fold_summary_carrier(row, identity, uid_identity, restated=restated)
            if not row["active"] and (row["display_order"] or 0) > row_id:
                continue  # explicitly linked legacy display copy
            kept = row["display_order"] if row["display_identity"] == identity else None
            order = first_id.setdefault(identity, row_id if kept is None else kept)
            # A payload hash can point at a different turn on the same clock tick. Preserve
            # legacy carriers but never assign an identified message another uid's slot.
            if uid := row["message_uid"]:
                if order in owners and owners[order] != uid and not restated:
                    order = row_id
                order = uid_slots.setdefault((uid, identity), order)
                owners.setdefault(order, uid)
            if not uid or (row["active"] and uid in multiple):
                order = row_id
            if order != row["display_order"] or identity != row["display_identity"]:
                updates.append((order, identity, row_id))
        conn.executemany(
            "UPDATE messages SET display_order = ?, display_identity = ? WHERE id = ?", updates)
