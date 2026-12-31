"""R25: a stopped worker takes its descendants with it."""
from __future__ import annotations

import signal
import subprocess
import sys
import time

import psutil
import pytest

from hermes_cli.panache_process_tree import kill_worker_tree

_PARENT = (
    "import subprocess, sys, time\n"
    "child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'], start_new_session=True)\n"
    "print(child.pid, flush=True)\n"
    "time.sleep(60)\n"
)


def _gone(pid: int) -> bool:
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline:
        try:
            if psutil.Process(pid).status() == psutil.STATUS_ZOMBIE:
                return True
        except psutil.NoSuchProcess:
            return True
        time.sleep(0.05)
    return False


@pytest.mark.platforms("posix")
@pytest.mark.parametrize("signum", [signal.SIGTERM, getattr(signal, "SIGKILL", signal.SIGTERM)])
def test_descendant_in_its_own_group_is_stopped_too(signum):
    parent = subprocess.Popen([sys.executable, "-c", _PARENT], stdout=subprocess.PIPE, text=True,
                              start_new_session=True)
    try:
        child = int(parent.stdout.readline())
        kill_worker_tree(parent.pid, signum)
        parent.wait(timeout=10)
        assert _gone(child)
    finally:
        if parent.poll() is None:
            parent.kill()
        parent.stdout.close()


def test_missing_pid_signals_nothing(monkeypatch):
    from agent import deadline

    monkeypatch.setattr(deadline, "kill_process_tree", lambda *a, **k: pytest.fail("signalled"))
    kill_worker_tree(0, signal.SIGTERM)
    kill_worker_tree(-1, signal.SIGTERM)
