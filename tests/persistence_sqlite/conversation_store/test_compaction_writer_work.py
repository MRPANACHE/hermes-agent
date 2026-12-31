"""A compaction must not re-read a long chat's archive while it holds the state.db writer (#173523)."""

import random

import pytest

from persistence.sqlite._holder import StoreHolder
from persistence.sqlite.conversation._store import display_reconcile, messages
from persistence.sqlite.conversation._store.sessions import create_session
from persistence.sqlite.conversation._store.uid_projection import UID_INDEX

SUMMARY = {"role": "user", "content": "[CONTEXT COMPACTION — REFERENCE ONLY] s", "_compressed_summary": True}


# Exercise concurrent readers and writers through the profile's WAL pool.
pytestmark = pytest.mark.requires_wal


def _turns(start, count):
    return [{"role": "assistant" if i % 2 else "user", "content": f"message {i}", "timestamp": 1727000000.0 + i}
            for i in range(start, start + count)]


def _compact(db, sid, tail):
    live = messages.get_messages_as_conversation(db, sid)
    messages.archive_and_compact(db, sid, [dict(SUMMARY), *live[len(live) - tail:]], tail_count=tail,
                                 watermark=messages.get_active_message_watermark(db, sid))


@pytest.fixture
def hashed(monkeypatch):
    """How many display keys were hashed while the writer was held."""
    count = {"writer": 0}
    real_identity, real_write, writing = messages._display_identity, StoreHolder._execute_write, []

    def identity(key):
        count["writer"] += bool(writing)
        return real_identity(key)

    def write(self, fn, *args, **kwargs):
        def inside(conn):
            writing.append(1)
            try:
                return fn(conn)
            finally:
                writing.pop()
        return real_write(self, inside, *args, **kwargs)

    monkeypatch.setattr(messages, "_display_identity", identity)
    monkeypatch.setattr(StoreHolder, "_execute_write", write)
    return count


def test_keys_hashed_inside_the_write_do_not_grow_with_the_archive(tmp_path, hashed):
    work = []
    with StoreHolder(tmp_path / "state.db") as db:
        for sid, archived in (("short", 40), ("long", 1200)):
            create_session(db, sid, source="desktop")
            messages.append_messages_batch(db, sid, _turns(0, archived))
            _compact(db, sid, 0)
            messages.append_messages_batch(db, sid, _turns(archived, 6))
            hashed["writer"] = 0
            _compact(db, sid, 4)
            work.append(hashed["writer"])
    assert work[1] == work[0]


def test_keys_hashed_inside_the_write_do_not_grow_with_every_carried_tail(tmp_path, hashed):
    """Each compaction carries a tail and leaves a summary behind; neither may be keyed again by the next ones."""
    work = []
    with StoreHolder(tmp_path / "state.db") as db:
        create_session(db, "chat", source="desktop")
        for cycle in range(12):
            messages.append_messages_batch(db, "chat", _turns(cycle * 10, 10))
            hashed["writer"] = 0
            _compact(db, "chat", 5)
            work.append(hashed["writer"])
    assert work[-1] == work[1]


def test_large_legacy_archive_is_rekeyed_before_the_writer(tmp_path, hashed):
    with StoreHolder(tmp_path / "legacy.db") as db:
        create_session(db, "chat", source="desktop")
        messages.append_messages_batch(db, "chat", _turns(0, 2400))
        _compact(db, "chat", 0)
        db._execute_write(lambda conn: conn.execute(
            "UPDATE messages SET display_identity=NULL, display_order=NULL WHERE session_id='chat' AND compacted=1"))
        db._execute_write(lambda conn: conn.execute(
            "UPDATE messages SET display_identity=zeroblob(0) WHERE session_id='chat' AND compacted=1 "
            "AND id=(SELECT MIN(id) FROM messages WHERE session_id='chat' AND compacted=1)"))

        hashed["writer"] = 0
        _compact(db, "chat", 0)

        assert hashed["writer"] < 10  # the inserted summary is hashed; the legacy archive is not
        assert db._read_one("SELECT COUNT(*) FROM messages WHERE session_id='chat' AND compacted=1 "
                            "AND display_identity IS NULL")[0] == 0


def test_compaction_rechecks_a_row_changed_after_display_precheck(tmp_path, monkeypatch):
    with StoreHolder(tmp_path / "precheck-race.db") as db:
        create_session(db, "chat", source="desktop")
        messages.append_messages_batch(db, "chat", _turns(0, 8))
        row_id = db._read_one("SELECT id FROM messages WHERE session_id='chat' ORDER BY id LIMIT 1")[0]
        db._execute_write(lambda conn: conn.execute("UPDATE messages SET display_identity=NULL WHERE id=?", (row_id,)))
        original_check = display_reconcile.check_display_keys
        calls = {"count": 0}

        def move_after_check(holder, session_id, reader):
            result = original_check(holder, session_id, reader)
            calls["count"] += 1
            if calls["count"] == 1:
                holder._execute_write(lambda conn: conn.execute(
                    "UPDATE messages SET content='edited after check' WHERE id=?", (row_id,)))
            return result

        monkeypatch.setattr(display_reconcile, "check_display_keys", move_after_check)
        _compact(db, "chat", 0)

        assert calls["count"] == 2
        with db._read_ctx() as conn:
            row = conn.execute("SELECT * FROM messages WHERE id=?", (row_id,)).fetchone()
            assert row["content"] == "edited after check"
            assert row["display_identity"] == messages._display_identity(messages._display_dedupe_key(db, row))


def test_carrier_is_refolded_when_compaction_rewinds_its_original(tmp_path):
    with StoreHolder(tmp_path / "carrier.db") as db:
        create_session(db, "chat", source="desktop")
        uid = "carried-user"
        uid_start = {"role": "user", "content": "original", "message_uid": uid}
        uid_carrier = {**SUMMARY, "message_uid": uid}
        messages.append_messages_batch(db, "chat", [uid_start, uid_carrier])
        first, carrier = [row[0] for row in db._read_all("SELECT id FROM messages ORDER BY id")]
        db._execute_write(lambda conn: conn.execute(
            "UPDATE messages SET active=0, compacted=1, display_identity=NULL, display_order=NULL WHERE id=?", (carrier,)))

        messages.archive_and_compact(db, "chat", [dict(SUMMARY)], tail_count=1)

        assert tuple(db._read_one("SELECT active, compacted FROM messages WHERE id=?", (first,))) == (0, 0)
        row = db._read_one("SELECT * FROM messages WHERE id=?", (carrier,))
        assert row["display_identity"] == messages._display_identity(messages._display_dedupe_key(db, row))
        assert row["display_order"] == carrier


def test_fresh_carrier_still_folds_without_uid_index(tmp_path):
    with StoreHolder(tmp_path / "without-uid-index.db") as db:
        create_session(db, "chat", source="desktop")
        uid = "carried-user"
        messages.append_messages_batch(db, "chat", [{"role": "user", "content": "original", "message_uid": uid}])
        db._execute_write(lambda conn: conn.execute(f"DROP INDEX IF EXISTS {UID_INDEX}"))

        messages.archive_and_compact(db, "chat", [{**SUMMARY, "message_uid": uid}])

        old, fresh = db._read_all("SELECT display_order, display_identity FROM messages ORDER BY id")
        assert tuple(old) == tuple(fresh)


class _Rollback(Exception):
    pass


def _disturb(rng, conn):
    """Compaction can take back or archive shown rows after the raw keys were captured."""
    ids = [row[0] for row in conn.execute("SELECT id FROM messages WHERE active = 1 OR compacted = 1")]
    for _ in range(rng.randint(0, 3)):
        row = rng.choice(ids)
        conn.execute(*rng.choice([
            ("UPDATE messages SET active = 0, compacted = 0 WHERE id = ?", (row,)),
            ("UPDATE messages SET active = 0, compacted = 1 WHERE id = ?", (row,)),
        ]))


def _break_slots(rng, conn):
    """What older builds left behind: a foreign slot or key, a shared or missing uid."""
    ids = [row[0] for row in conn.execute("SELECT id FROM messages")]
    for _ in range(rng.randint(0, 3)):
        column = rng.choice(["display_order", "display_identity", "message_uid"])
        value = "NULL" if rng.random() < 0.3 else f"(SELECT {column} FROM messages WHERE id = {rng.choice(ids)})"
        conn.execute(f"UPDATE messages SET {column} = {value} WHERE id = ?", (rng.choice(ids),))


def test_a_checked_write_leaves_the_same_rows_as_a_walk_of_the_whole_chat(tmp_path):
    moved = 0
    for seed in range(4):
        rng = random.Random(seed)
        with StoreHolder(tmp_path / f"{seed}.db") as db:
            create_session(db, "s", source="desktop")
            for step in range(6):
                messages.append_messages_batch(db, "s", [
                    {**turn, "content": rng.choice(["go", "ok", "long " * 700]), "timestamp": 1727000000.0 + step // 2}
                    for turn in _turns(step, rng.randint(2, 6))])
                if rng.random() < 0.6:
                    _compact(db, "s", rng.randint(0, 4))
                db._execute_write(lambda conn, rng=rng: _break_slots(rng, conn))
                results, disturbance = [], rng.random()

                def write(conn, checked, results=results, disturbance=disturbance):
                    _disturb(random.Random(disturbance), conn)
                    sql = "SELECT id, display_order, display_identity FROM messages WHERE active = 1 OR compacted = 1"
                    before = [tuple(row) for row in conn.execute(sql)]
                    if checked:
                        display_reconcile.reconcile_display_orders(db, conn, "s", checked)
                    else:
                        walk = conn.execute("SELECT * FROM messages WHERE active = 1 OR compacted = 1 ORDER BY id")
                        display_reconcile._fold(db, conn, "s", (walk,), check._replace(upto=0))
                    results.append([tuple(row) for row in conn.execute(sql)])
                    results.append(before)
                    raise _Rollback

                with db._read_ctx(pooled_only=True) as reader:
                    assert reader is not None
                    check = display_reconcile.check_display_keys(db, "s", reader)
                    for checked in (None, check):
                        try:
                            db._execute_write(lambda conn, checked=checked: write(conn, checked))
                        except _Rollback:
                            pass
                assert results[2] == results[0], (seed, step)
                moved += results[0] != results[1]
    assert moved > 0  # the histories really had slots to repair
