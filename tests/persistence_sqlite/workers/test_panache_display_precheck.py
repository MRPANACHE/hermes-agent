"""A worker's compaction keys the old archive before the write, not while it holds the writer."""
import pytest

from persistence.sqlite._holder import StoreHolder
from persistence.sqlite.conversation._store import messages
from tests.persistence_sqlite.workers._runtime_worker import worker as worker  # noqa: PLC0414 -- the self-alias is load-bearing: it suppresses F811 for the pytest fixture parameter shadowing this import

SUMMARY = {'role': 'user', 'content': '[CONTEXT COMPACTION — REFERENCE ONLY] s', '_compressed_summary': True}

# The key check runs on a pooled WAL reader; without one the write walks the whole chat.
pytestmark = pytest.mark.requires_wal


@pytest.fixture
def hashed(monkeypatch):
    """How many display keys were hashed while the writer was held."""
    count = {'writer': 0}
    real_identity, real_write, writing = messages._display_identity, StoreHolder._execute_write, []

    def identity(key):
        count['writer'] += bool(writing)
        return real_identity(key)

    def write(self, fn, *args, **kwargs):
        def inside(conn):
            writing.append(1)
            try:
                return fn(conn)
            finally:
                writing.pop()
        return real_write(self, inside, *args, **kwargs)

    monkeypatch.setattr(messages, '_display_identity', identity)
    monkeypatch.setattr(StoreHolder, '_execute_write', write)
    return count


def test_worker_compaction_does_not_key_the_archive_under_the_writer(worker, hashed):
    persistence, store = worker
    holder = persistence.holder()
    messages.append_messages_batch(holder, 'owned', [
        {'role': 'assistant' if i % 2 else 'user', 'content': f'message {i}', 'timestamp': 1727000000.0 + i}
        for i in range(300)])
    store.archive_and_compact('owned', [dict(SUMMARY)], tail_count=0, model_config_patch=None)
    store.append_messages_batch('owned', [{'role': 'user', 'content': 'next'}, {'role': 'assistant', 'content': 'answer'}])

    covered = list(persistence.messages.active_message_ids('owned'))
    hashed['writer'] = 0
    store.archive_and_compact('owned', [dict(SUMMARY)], tail_count=0, model_config_patch=None, covered_ids=covered)

    assert store.failure is None and store.journal['pending'] == []
    assert hashed['writer'] < 20  # the new summary and what moved, not the 300 archived rows
