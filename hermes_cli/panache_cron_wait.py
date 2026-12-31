"""Een cronvuring wacht een geplande gateway-afsluiting uit (R13) en krijgt tijd om in te dienen (C05).

Alleen aanroepen binnen ``wait_for_drain()`` wachten; andere clients houden het antwoord van de
maker. Er is dan nog niets ingediend, dus wachten voert niets twee keer uit.
"""
from __future__ import annotations

from contextlib import contextmanager
import contextvars
from pathlib import Path
import time

DRAIN_WAIT_S = 300.0
# Indienen wacht op de eigenaar, die bij lange state.db-schrijfacties pas na minuten antwoordt.
RPC_BUDGETS = {"cron.submit": 240}
_WAIT_FOR_DRAIN: contextvars.ContextVar[bool] = contextvars.ContextVar("wait_for_drain", default=False)


@contextmanager
def wait_for_drain():
    """``connect_gateway`` calls inside wait out a draining owner instead of failing."""
    token = _WAIT_FOR_DRAIN.set(True)
    try:
        yield
    finally:
        _WAIT_FOR_DRAIN.reset(token)


def waiting_for_drain() -> bool:
    return _WAIT_FOR_DRAIN.get()


def ensure_outside_drain(ensure, home: Path, **options):
    """``ensure(home, **options)``, repeated until the owner is no longer draining, at most
    :data:`DRAIN_WAIT_S`. While the drain marker stands nothing is started or replaced."""
    if not waiting_for_drain():
        return ensure(home, **options)
    from gateway.drain_control import drain_requested
    from hermes_cli.gateway_runtime import GatewayDiscovery

    deadline = time.monotonic() + DRAIN_WAIT_S
    while (left := deadline - time.monotonic()) > 0:
        if not drain_requested(home=home):
            result = ensure(home, timeout=left, **options)
            if result.state != "draining":
                return result
        time.sleep(min(0.1, left))
    return GatewayDiscovery("starting", reason_code="deadline")
