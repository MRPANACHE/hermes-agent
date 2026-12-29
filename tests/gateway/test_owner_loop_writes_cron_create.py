"""Cron fire creation commits its session off the owner loop: a held SQLite writer must not stall
every session, Stop and socket the owner serves while ``cron.submit`` creates the fire's session."""
import asyncio
import sqlite3
import threading
import time
from types import SimpleNamespace

import pytest

from cron import jobs
from gateway import run, session_cron
from gateway.config import GatewayConfig
from gateway.session import SessionStore
from gateway.session_authority import SessionAuthority
from persistence.sqlite.authority._local import CRON_SESSION_CREATE_PATIENCE_S
from persistence.sqlite.conversation._store import messages as messages_store
from persistence.sqlite.conversation._store.sessions import create_session
from persistence_assembly import store_location
from tests.fixtures.storage_holder import raw_holder
from tests.gateway.fixtures.storage_handles import close_storage_handles, storage_handle


def test_cron_submit_creation_commit_waits_off_the_owner_loop(tmp_path, monkeypatch):
    monkeypatch.setenv('HERMES_HOME', str(tmp_path))
    monkeypatch.setattr(run, '_load_gateway_config', lambda: {'model': {}, 'platform_toolsets': {'cli': []}})
    with jobs.use_cron_store(tmp_path / 'cron'):
        job = jobs.create_job(prompt='report', schedule='every 1h', deliver='local', model='fixture')
        db = storage_handle(tmp_path)
        runner = SimpleNamespace(_draining=False, session_store=SessionStore(tmp_path / 'sessions', GatewayConfig()),
                                 adapters={})
        authority = SessionAuthority(runner, profile_id=str(tmp_path), instance_id='test', persistence=db,
                                     epoch=db.runtime.begin_epoch(instance_id='test'))
        monkeypatch.setattr(authority, '_schedule', lambda ref: None)
        runner.session_authority = authority

        async def probe():
            # Warm the creation path (cold imports are not the write under test).
            await session_cron.operation(authority, 'submit', {'job_id': job['id'], 'request_id': 'warm',
                                                               'extra_prompt': None})
            raw_holder(db)._WRITE_PATIENCE_S = 0.05
            held, release = threading.Event(), threading.Event()

            def hold_writer():  # another process's writer
                other = sqlite3.connect(store_location(db.scope), timeout=10)
                other.execute('BEGIN IMMEDIATE')
                held.set()
                release.wait(5)
                other.rollback()
                other.close()
            threading.Thread(target=hold_writer, daemon=True).start()
            assert await asyncio.to_thread(held.wait, 5)
            gaps = []
            stopped = asyncio.Event()

            async def ticker():
                last = time.monotonic()
                while not stopped.is_set():
                    try:
                        await asyncio.wait_for(stopped.wait(), timeout=0.02)
                        return
                    except TimeoutError:
                        pass
                    now = time.monotonic()
                    gaps.append(now - last)
                    last = now
            tick = asyncio.create_task(ticker())
            submit = asyncio.create_task(session_cron.operation(
                authority, 'submit', {'job_id': job['id'], 'request_id': 'fire', 'extra_prompt': None}))
            release_timer = threading.Timer(2.5, release.set)
            release_timer.start()
            try:
                receipt = await asyncio.wait_for(submit, 10)
            finally:
                release.set()
                release_timer.cancel()
                stopped.set()
                await tick
            assert len(db.admissions.list(session_id=receipt['session_id'], pending_only=False)) == 1
            assert max(gaps) < 0.5, max(gaps)
            assert CRON_SESSION_CREATE_PATIENCE_S >= 120
        try:
            asyncio.run(probe())
        finally:
            db.close()


def test_cron_submit_creation_waits_off_owner_loop_during_transcript_compaction(tmp_path, monkeypatch):
    monkeypatch.setenv('HERMES_HOME', str(tmp_path))
    monkeypatch.setattr(run, '_load_gateway_config', lambda: {'model': {}, 'platform_toolsets': {'cli': []}})
    with jobs.use_cron_store(tmp_path / 'cron'):
        job = jobs.create_job(prompt='report', schedule='every 1h', deliver='local', model='fixture')
        db = storage_handle(tmp_path)
        holder = raw_holder(db)
        runner = SimpleNamespace(_draining=False, session_store=SessionStore(tmp_path / 'sessions', GatewayConfig()),
                                 adapters={})
        authority = SessionAuthority(runner, profile_id=str(tmp_path), instance_id='test', persistence=db,
                                     epoch=db.runtime.begin_epoch(instance_id='test'))
        monkeypatch.setattr(authority, '_schedule', lambda ref: None)
        runner.session_authority = authority

        async def probe():
            await session_cron.operation(authority, 'submit', {'job_id': job['id'], 'request_id': 'warm',
                                                               'extra_prompt': None})
            create_session(holder, 'compressing', source='desktop')
            messages_store.append_message(holder, 'compressing', 'user', 'question')
            messages_store.append_message(holder, 'compressing', 'assistant', 'answer')
            holder._WRITE_PATIENCE_S = 0.05

            entered, release = threading.Event(), threading.Event()
            original_reconcile = messages_store.reconcile_display_orders

            def hold_reconcile(*args):
                entered.set()
                if not release.wait(5):
                    raise AssertionError('compaction test hold was not released')
                return original_reconcile(*args)

            monkeypatch.setattr(messages_store, 'reconcile_display_orders', hold_reconcile)
            compacted, errors = [], []

            def compact():
                try:
                    compacted.append(messages_store.archive_and_compact(
                        holder, 'compressing', [{'role': 'user', 'content': '[summary]'}], tail_count=0))
                except Exception as exc:
                    errors.append(exc)

            compaction = threading.Thread(target=compact, daemon=True)
            compaction.start()
            try:
                assert await asyncio.to_thread(entered.wait, 5)
                gaps = []
                stopped = asyncio.Event()

                async def ticker():
                    last = time.monotonic()
                    while not stopped.is_set():
                        try:
                            await asyncio.wait_for(stopped.wait(), timeout=0.02)
                            return
                        except TimeoutError:
                            pass
                        now = time.monotonic()
                        gaps.append(now - last)
                        last = now

                tick = asyncio.create_task(ticker())
                submit = asyncio.create_task(session_cron.operation(
                    authority, 'submit', {'job_id': job['id'], 'request_id': 'during-compaction', 'extra_prompt': None}))
                release_timer = threading.Timer(2.5, release.set)
                release_timer.start()
                try:
                    receipt = await asyncio.wait_for(submit, 10)
                finally:
                    release_timer.cancel()
                    stopped.set()
                    await tick
                await asyncio.to_thread(compaction.join, 5)
                assert not compaction.is_alive()
                assert not errors, errors
                assert compacted
                assert len(db.admissions.list(session_id=receipt['session_id'], pending_only=False)) == 1
                assert max(gaps) < 0.5, max(gaps)
            finally:
                release.set()
                await asyncio.to_thread(compaction.join, 5)

        try:
            asyncio.run(probe())
        finally:
            db.close()


@pytest.mark.requires_wal  # the key check reads the archive on a pooled reader, ahead of the write
def test_cron_submit_does_not_wait_for_archived_tool_bodies(tmp_path, monkeypatch):
    monkeypatch.setenv('HERMES_HOME', str(tmp_path))
    monkeypatch.setattr(run, '_load_gateway_config', lambda: {'model': {}, 'platform_toolsets': {'cli': []}})
    db = storage_handle(tmp_path)
    holder = raw_holder(db)
    runner = SimpleNamespace(_draining=False, session_store=SessionStore(tmp_path / 'sessions', GatewayConfig()),
                             adapters={})
    authority = SessionAuthority(runner, profile_id=str(tmp_path), instance_id='test', persistence=db,
                                 epoch=db.runtime.begin_epoch(instance_id='test'))
    monkeypatch.setattr(authority, '_schedule', lambda ref: None)
    runner.session_authority = authority
    create_session(holder, 'long', source='desktop')
    body = 'archived output ' * 2048

    def seed(conn):
        for i in range(1200):
            messages_store._insert_message_rows(holder, conn, 'long', [{'role': 'tool',
                'content': body, 'tool_call_id': f'old-{i}', 'timestamp': float(i)}], prune_checkpoints=False)
        duplicate = {'role': 'tool', 'content': 'carried output', 'tool_call_id': 'carry',
                     'timestamp': 1300.0, 'message_uid': 'carried-tool'}
        for _ in range(2):
            messages_store._insert_message_rows(holder, conn, 'long', [duplicate.copy()], prune_checkpoints=False)
        conn.execute("UPDATE messages SET active = 0, compacted = 1 WHERE session_id = 'long'")
        # A legacy/mutated row has no trustworthy cached key and must still be repaired.
        conn.execute("UPDATE messages SET content = 'edited' WHERE tool_call_id = 'old-0'")
        conn.execute("UPDATE messages SET display_identity = zeroblob(32), display_order = id "
                     "WHERE id = (SELECT MAX(id) FROM messages WHERE tool_call_id = 'carry')")

    holder._execute_write(seed)
    messages_store.append_message(holder, 'long', 'user', 'latest question')
    entered, competing, release = threading.Event(), threading.Event(), threading.Event()
    reconcile = messages_store.reconcile_display_orders
    key = messages_store._display_dedupe_key
    writing = threading.local()

    def at_reconcile(*args):
        entered.set()
        assert competing.wait(10)
        writing.held = True
        try:
            return reconcile(*args)
        finally:
            writing.held = False

    def slow_archived_body(current_holder, row):
        if getattr(writing, 'held', False) and row['role'] == 'tool' and row['content'] == body:
            assert release.wait(15), 'archived payload processing held the writer'
        return key(current_holder, row)

    monkeypatch.setattr(messages_store, 'reconcile_display_orders', at_reconcile)
    monkeypatch.setattr(messages_store, '_display_dedupe_key', slow_archived_body)

    async def probe():
        compact = asyncio.create_task(asyncio.to_thread(messages_store.archive_and_compact,
            holder, 'long', [{'role': 'user', 'content': '[summary]'}]))
        try:
            assert await asyncio.to_thread(entered.wait, 10)
            competing.set()
            receipt = await asyncio.wait_for(session_cron.operation(authority, 'submit', {
                'job_id': job['id'], 'request_id': 'during-large-compaction', 'extra_prompt': None}), 5)
            assert len(db.admissions.list(session_id=receipt['session_id'], pending_only=False)) == 1
        finally:
            competing.set()
            release.set()
            assert await compact == 1

    with jobs.use_cron_store(tmp_path / 'cron'):
        job = jobs.create_job(prompt='report', schedule='every 1h', deliver='local', model='fixture')
        asyncio.run(probe())
    with holder._read_ctx() as conn:
        assert conn.execute("SELECT count(*) FROM messages WHERE session_id = 'long' AND compacted = 1 "
                            "AND display_identity IS NOT NULL").fetchone()[0] == 1203
        assert conn.execute("SELECT content FROM messages WHERE tool_call_id = 'old-1'").fetchone()[0] == body
        assert conn.execute("SELECT count(DISTINCT display_order) FROM messages "
                            "WHERE tool_call_id = 'carry'").fetchone()[0] == 1
