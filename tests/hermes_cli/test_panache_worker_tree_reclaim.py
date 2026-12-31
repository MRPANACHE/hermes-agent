"""K23: reclaiming a card worker stops everything it started, not only its own process."""
from __future__ import annotations

import subprocess
import sys
import time

import psutil
import pytest

from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_dispatch as kbd

_WORKER = (
    "import subprocess, sys, time\n"
    "child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'], start_new_session=True)\n"
    "print(child.pid, flush=True)\n"
    "time.sleep(60)\n"
)


@pytest.mark.platforms("posix")
def test_reclaim_stops_a_child_outside_the_worker_group():
    worker = subprocess.Popen([sys.executable, "-c", _WORKER], stdout=subprocess.PIPE, text=True,
                              start_new_session=True)
    try:
        child = psutil.Process(int(worker.stdout.readline()))
        info = kbd._terminate_reclaimed_worker(worker.pid, f"{kb._host_prefix()}test")
        worker.wait(timeout=10)
        assert info["termination_attempted"]
        deadline = time.monotonic() + 10
        while child.is_running() and child.status() != psutil.STATUS_ZOMBIE and time.monotonic() < deadline:
            time.sleep(0.05)
        assert not child.is_running() or child.status() == psutil.STATUS_ZOMBIE
    finally:
        if worker.poll() is None:
            worker.kill()
        worker.stdout.close()


def test_a_given_signal_hook_is_used_unchanged():
    def hook(pid, signum):
        return None

    assert kbd._kill_fn(hook) is hook
