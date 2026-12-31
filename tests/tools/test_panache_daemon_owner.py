"""A harness daemon another live process started survives this process's session teardown and exit."""
import json
import os
import subprocess
import sys

import pytest

from browser import session_lifecycle
from hermes_cli.process_identity import SPAWN_ENV_VAR, install_id, process_birth, spawn_env
from tools import browser_use_cli

pytestmark = pytest.mark.skipif(os.name != "posix", reason="reads another process's spawn tag")

_PURPOSE = "browser-harness-daemon"
_SLEEP = [sys.executable, "-c", "import time; time.sleep(60)"]


@pytest.fixture
def spawn():
    procs = []

    def _spawn(env=None):
        proc = subprocess.Popen(_SLEEP, stdin=subprocess.DEVNULL, env={**os.environ, **(env or {})})
        procs.append(proc)
        return proc

    yield _spawn
    for proc in procs:
        proc.kill()
        proc.wait(timeout=10)


def _tag(maker: int, birth: float) -> dict:
    return {SPAWN_ENV_VAR: f"v1:{install_id()}:{_PURPOSE}:{maker}:{birth:.3f}"}


@pytest.fixture
def daemons(tmp_path, spawn, monkeypatch):
    """One driven daemon per kind of maker; returns ``(identities, names reloaded so far)``."""
    import psutil

    maker = spawn()
    birth = process_birth(psutil.Process(maker.pid))
    envs = {
        "mine": spawn_env(_PURPOSE),
        "theirs": _tag(maker.pid, birth),
        "orphan": _tag(maker.pid, birth - 100),  # the pid was reused: its starter is gone
        "untagged": {SPAWN_ENV_VAR: ""},
    }
    identities = {}
    for name, env in envs.items():
        proc = spawn(env)
        (tmp_path / f"bu-{name}.pid").write_text(json.dumps({"pid": proc.pid, "started": 1}), encoding="utf-8")
        identities[name] = browser_use_cli.daemon_identity({"BH_RUNTIME_DIR": str(tmp_path), "BU_NAME": name})
    reloaded = set()
    monkeypatch.setattr(browser_use_cli, "_driven_daemons", {key: "home" for key in identities.values()})
    monkeypatch.setattr(browser_use_cli, "_reload_daemons", lambda ds: reloaded.update(d[-1] for d in ds))
    return identities, reloaded


def test_session_teardown_leaves_another_processs_daemon(daemons):
    identities, reloaded = daemons
    claimed = browser_use_cli.forget_driven_daemons(list(identities.values()))
    browser_use_cli.stop_released_daemons(claimed)
    assert reloaded == {"mine", "orphan"}


def test_process_exit_leaves_another_processs_daemon(daemons, monkeypatch):
    _identities, reloaded = daemons
    monkeypatch.setattr(session_lifecycle._bs(), "_cleanup_done", False)
    session_lifecycle.emergency_cleanup_all_sessions()
    assert reloaded == {"mine", "orphan"}


def test_a_browser_switch_still_stops_every_driven_daemon(daemons):
    """``/browser connect|disconnect``: later calls must not keep driving the old browser."""
    _identities, reloaded = daemons
    session_lifecycle.cleanup_all_browsers()
    assert reloaded == {"mine", "theirs", "orphan", "untagged"}
