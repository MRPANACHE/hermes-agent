"""R13: a waiting caller outlasts a planned drain; everyone else gets the answer at once."""
from __future__ import annotations

import pytest

from gateway import drain_control
from hermes_cli import gateway_client, gateway_runtime as runtime, panache_cron_wait as cron_wait
from hermes_cli.gateway_runtime import GatewayDiscovery


@pytest.fixture
def home(tmp_path, monkeypatch):
    home = tmp_path / "profile"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.delenv("HERMES_TUI_GATEWAY_URL", raising=False)
    monkeypatch.setattr(runtime, "_update_fenced", lambda homes: False)
    return home


def _verdicts(*states):
    pending, calls = list(states), []

    def ensure(home, **options):
        calls.append(options)
        return GatewayDiscovery(pending.pop(0) if len(pending) > 1 else pending[0])

    return ensure, calls


def test_without_the_wait_a_draining_owner_is_answered_at_once(home):
    ensure, calls = _verdicts("draining", "ready")
    assert cron_wait.ensure_outside_drain(ensure, home, idle_exit=True).state == "draining"
    assert calls == [{"idle_exit": True}]


def test_a_waiting_caller_asks_again_until_the_drain_is_over(home):
    ensure, calls = _verdicts("draining", "draining", "ready")
    with cron_wait.wait_for_drain():
        assert cron_wait.ensure_outside_drain(ensure, home, idle_exit=True).state == "ready"
    assert len(calls) == 3
    assert all(0 < options["timeout"] <= cron_wait.DRAIN_WAIT_S for options in calls)


def test_nothing_is_ensured_while_the_drain_marker_stands(home, monkeypatch):
    marker = iter([True, True, False])
    monkeypatch.setattr(drain_control, "drain_requested", lambda **kwargs: next(marker))
    ensure, calls = _verdicts("ready")
    with cron_wait.wait_for_drain():
        assert cron_wait.ensure_outside_drain(ensure, home).state == "ready"
    assert len(calls) == 1 and next(marker, None) is None


def test_the_wait_is_bounded(home, monkeypatch):
    monkeypatch.setattr(cron_wait, "DRAIN_WAIT_S", 0.2)
    ensure, _ = _verdicts("draining")
    with cron_wait.wait_for_drain():
        verdict = cron_wait.ensure_outside_drain(ensure, home)
    assert (verdict.state, verdict.reason_code) == ("starting", "deadline")


@pytest.mark.asyncio
async def test_connect_gateway_waits_past_the_drain_to_the_next_verdict(home, monkeypatch):
    verdicts = [GatewayDiscovery("draining", reason_code="stopping"),
                GatewayDiscovery("inaccessible", reason_code="permission_denied")]
    monkeypatch.setattr(runtime, "ensure_gateway_runtime", lambda h, **options: verdicts.pop(0))
    with cron_wait.wait_for_drain():
        with pytest.raises(gateway_client.GatewayUnavailableError, match="permission_denied"):
            async with gateway_client.connect_gateway():
                pass
    assert verdicts == []
