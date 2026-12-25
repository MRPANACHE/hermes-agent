"""Cron: bounded exit of the restart-safe external worker once its run has ended.

On the pax/noor lines ``_run_agent_with_watchdog`` runs the agent on a ``ThreadPoolExecutor``
thread inside this worker; when the inactivity watchdog gives up on an agent that never returns,
``shutdown(wait=False)`` leaves that thread blocked and interpreter exit joins it
(``concurrent.futures.thread._python_exit``, then ``threading._shutdown``), so ``SystemExit``
never completes. Workers outlived their terminal execution row by days (11-12 Dec 2026),
holding the profile's ``state.db``: the updater refuses a delivery while a database has such a
stray holder.

On this line an agent job no longer runs in the worker: ``run_job`` hands it to the profile's
gateway (``cron.scheduler_authority.run_canonical_job``) and the worker only polls the receipt.
This module is the same safety net for what the worker still runs itself (script jobs, their
helper threads, abandoned executor threads): any non-daemon thread still alive at exit would
otherwise keep the worker, its ``state.db`` handle and its ``hermes-worker-cron-*`` scope alive.
It does not bound the wait for the gateway's receipt: the backstop arms only after the payload
has returned or raised.

The healthy exit is unchanged: the worker still raises ``SystemExit``, so threads join, a
deferred session teardown can finish and atexit cleanup runs. A daemon backstop bounds it:
``EXIT_GRACE_SECONDS`` after the payload returned (or raised) it logs what still blocks the
exit, kills in-flight foreground commands, drains the log queue and ``os._exit``s with the
same code. Its stdio MCP servers are reaped by ``tools/mcp_death_supervisor.py``, which
outlives the worker for exactly that. The backstop thread starts before the payload: the
stuck agents of 11-12 Dec 2026 hung under thread exhaustion, when a thread started at exit
could itself fail.
"""

from __future__ import annotations

import contextlib
import logging
import os
import sys
import threading
import time
import traceback
from typing import Callable

logger = logging.getLogger(__name__)

# Long enough for an agent that honours the watchdog's hard interrupt to wind down and for
# atexit cleanup (MCP, browser, kernels, token-usage drain) to finish.
EXIT_GRACE_SECONDS = 60.0


def run_payload_with_bounded_exit(run_payload: Callable[[], bool]) -> int:
    """Run the worker payload; return its exit code (0 when it processed the run, else 1) with
    the hard-exit backstop armed for when interpreter exit outlasts ``EXIT_GRACE_SECONDS``."""
    exit_code = 1
    payload_done = threading.Event()

    def _backstop() -> None:
        payload_done.wait()
        time.sleep(EXIT_GRACE_SECONDS)
        _force_exit(exit_code)

    # health: allow HX012 -- process-level backstop, started before any profile scope is bound
    threading.Thread(target=_backstop, name="cron-worker-exit-backstop", daemon=True).start()
    try:
        exit_code = 0 if run_payload() else 1
    finally:
        payload_done.set()
    return exit_code


def _exit_blockers() -> str:
    """Name and stack of every thread interpreter exit still waits for."""
    frames = sys._current_frames()
    blockers = [t for t in threading.enumerate()
                if not t.daemon and t is not threading.main_thread()]
    return "\n".join(
        f"{t.name}:\n{''.join(traceback.format_stack(frames[t.ident])) if t.ident in frames else ''}"
        for t in blockers) or "(no thread: atexit cleanup)"


def _force_exit(exit_code: int) -> None:
    with contextlib.suppress(Exception):
        logger.error("Cron external worker still alive %.0fs after its run ended; forcing exit "
                     "%d. Blocking exit:\n%s", EXIT_GRACE_SECONDS, exit_code, _exit_blockers())
    with contextlib.suppress(Exception):
        # os._exit skips their cleanup; they run in their own process group and would linger.
        from terminal_backends.environment_foreground import kill_live_foreground_processes
        kill_live_foreground_processes(now=True)
    for stream in (sys.stdout, sys.stderr):
        with contextlib.suppress(Exception):
            stream.flush()
    with contextlib.suppress(Exception):
        # File logs sit behind a QueueListener whose atexit drain os._exit skips; bounded.
        from hermes_logging import drain_log_queue
        drain_log_queue(timeout=1.0)
    os._exit(exit_code)
