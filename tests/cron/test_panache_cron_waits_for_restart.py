"""C04: a cron run connects to the owner as a caller that waits out a gateway restart."""
from __future__ import annotations

from contextlib import asynccontextmanager

from cron import scheduler_authority
from gateway import session_cron
from hermes_cli import gateway_client, panache_cron_wait


def test_the_cron_connect_waits_for_a_restart(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    monkeypatch.setattr(session_cron, "owner_for_home", lambda home: None)
    waiting = []

    class Peer:
        async def rpc(self, method, **params):
            if method == "cron.submit":
                return {"session_id": "owner-session", "admission_id": "admission"}
            return {"status": "terminal", "result": [True, "document", "answer", None]}

    @asynccontextmanager
    async def connected():
        waiting.append(panache_cron_wait.waiting_for_drain())
        yield Peer()

    monkeypatch.setattr(gateway_client, "connect_gateway", connected)
    result = scheduler_authority.run_canonical_job({"id": "abc012345678", "execution_id": "fire"})

    assert result == (True, "document", "answer", None)
    assert waiting == [True]
    assert not panache_cron_wait.waiting_for_drain()
