"""A session-sidecar write whose owner reply is lost must not strand the worker's journal."""
from agent.runtime_session_store import RuntimeSessionStore, WorkerReceiptTimeout


def test_committed_sidecar_with_lost_ack_recovers_exactly_once(tmp_path):
    from tests.fixtures.storage_holder import raw_holder
    from tests.fixtures.storage_seed import seed_session
    from tests.gateway.fixtures.storage_handles import storage_handle

    db = storage_handle(tmp_path)
    seed_session(db, 'owned', 'cli')
    epoch = db.runtime.begin_epoch(instance_id='fixture')
    scope = dict(epoch=epoch, execution_id='worker', session_id='owned', generation=0)
    db.worker_executions.register(**scope, kind='compute', adoption_secret='fixture')
    requests = []

    def rpc(method, **params):
        requests.append(params)
        result = db.worker_executions.persist_operation(**params)
        if len(requests) == 1:
            raise WorkerReceiptTimeout('worker_receipt_timeout')
        return result

    store = RuntimeSessionStore(rpc, scope, tmp_path / 'outbox')
    try:
        store.patch_session_model_config('owned', {'_usage_anchor': {'fixture': 1}})
        assert len(requests) == 2 and requests[0] == requests[1]
        with raw_holder(db)._read_ctx() as conn:
            assert conn.execute('SELECT count(*) FROM worker_receipts').fetchone()[0] == 1
        assert store.journal['pending'] == []
        assert store.flush_token_counts()
    finally:
        store._outbox_owner.close()
        db.close()
