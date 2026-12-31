"""C05: submitting a cron run is given longer than an ordinary request."""
from __future__ import annotations

import asyncio
import json

import pytest
from websockets.protocol import State

from hermes_cli import gateway_client


class SlowOwner:
    """Answers every request after 0.2 s."""

    state = State.OPEN

    def __init__(self):
        self.replies = asyncio.Queue()

    async def send(self, raw):
        frame = json.dumps({"id": json.loads(raw)["id"], "result": {"ok": True}})
        asyncio.get_running_loop().call_later(0.2, self.replies.put_nowait, frame)

    async def __aiter__(self):
        while True:
            yield await self.replies.get()


@pytest.mark.asyncio
async def test_only_cron_submit_outlasts_the_ordinary_budget(monkeypatch):
    monkeypatch.setattr(gateway_client, "DEFAULT_RPC_TIMEOUT", 0.02)
    async with gateway_client.GatewayClient(SlowOwner()) as client:
        assert await client.rpc("cron.submit", job_id="job") == {"ok": True}
        with pytest.raises(TimeoutError):
            await client.rpc("cron.status", job_id="job")
