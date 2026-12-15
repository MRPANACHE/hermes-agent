"""A restart-safe cron worker exits once its run has ended, even when the agent never returns.

``_run_agent_with_watchdog`` runs the agent on a ``ThreadPoolExecutor`` thread. When the
inactivity watchdog gives up on it, ``shutdown(wait=False)`` leaves that thread blocked, and
interpreter exit joins it: Pax's and Noor's workers (11-12 Dec 2026, "last activity:
initializing") stayed alive for days after their execution rows turned ``failed``, holding the
profile's ``state.db`` so the updater refused deliveries for a stray holder.

Both cases drive the real ``python -m cron.scheduler --external-worker-file`` entry point on a
real claim; only the model side (``AIAgent``, the provider) is faked.
"""

from __future__ import annotations

import json
import os
import sqlite3
import subprocess
import sys
import time
from datetime import timedelta
from pathlib import Path

import pytest

_REPO = Path(__file__).resolve().parents[2]

_CLAIM = """
import json, os, sys
from pathlib import Path
from cron.executions import mark_execution_handoff_pending
from cron.scheduler_provider import InProcessCronScheduler

claim = InProcessCronScheduler().claim_fire(sys.argv[1])
mark_execution_handoff_pending(claim["execution_id"])
payload = Path(os.environ["HERMES_HOME"]) / (claim["execution_id"] + ".json")
payload.write_text(json.dumps({"job": claim, "profile_home": os.environ["HERMES_HOME"],
                               "multiplex_active": False}))
print(json.dumps({"execution_id": claim["execution_id"], "payload": str(payload)}))
"""

# The worker module runs as a fresh ``__main__`` copy: only late-imported names are seams.
_WORKER = """
import atexit, runpy, sys, threading
from pathlib import Path
from unittest.mock import MagicMock

payload, ack, marker, mode = sys.argv[1:5]

import cron.scheduler_worker_exit as worker_exit
worker_exit.EXIT_GRACE_SECONDS = 1.0

import hermes_cli.runtime_provider as runtime_provider
runtime_provider.resolve_runtime_provider = lambda *a, **k: {
    "api_key": "test-key", "base_url": "https://example.invalid/v1",
    "provider": "openrouter", "api_mode": "chat_completions"}


def run_conversation(*_a, **_k):
    Path(marker).write_text("agent started")
    if mode == "returns":
        return {"final_response": "ok"}
    threading.Event().wait()  # never returns and ignores the watchdog's interrupt


agent = MagicMock()
agent.run_conversation.side_effect = run_conversation
agent.get_activity_summary.return_value = {"seconds_since_activity": 3600.0}
import run_agent
run_agent.AIAgent = MagicMock(return_value=agent)

atexit.register(lambda: Path(marker + ".atexit").write_text("ran"))
sys.argv = ["cron.scheduler", "--external-worker-file", payload, "--ack-file", ack]
runpy.run_module("cron.scheduler", run_name="__main__", alter_sys=True)
"""


def _env(home: Path) -> dict:
    env = {k: v for k, v in os.environ.items()
           if not k.startswith(("HERMES_", "_HERMES_"))
           and not k.endswith(("_API_KEY", "_TOKEN"))}
    env.update(HERMES_HOME=str(home), PYTHONPATH=str(_REPO), HERMES_CRON_TIMEOUT="1")
    return env


def _claimed_payload(home: Path) -> dict:
    from hermes_time import now

    (home / "cron").mkdir(parents=True)
    job = {"id": "stuck", "name": "stuck", "prompt": "probe", "model": "test-model",
           "schedule": {"kind": "interval", "minutes": 240},
           "next_run_at": (now() - timedelta(minutes=5)).isoformat(),
           "enabled": True, "state": "scheduled", "deliver": "local",
           "repeat": {"times": None, "completed": 0}}
    (home / "cron" / "jobs.json").write_text(json.dumps({"jobs": [job]}))
    claim = subprocess.run([sys.executable, "-c", _CLAIM, "stuck"], env=_env(home), cwd=_REPO,
                           stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=90,
                           check=False)
    assert claim.returncode == 0, claim.stdout + claim.stderr
    return json.loads(claim.stdout.strip().splitlines()[-1])


def _execution(home: Path, execution_id: str) -> tuple:
    with sqlite3.connect(home / "cron" / "executions.db") as conn:
        return conn.execute("SELECT status, error FROM executions WHERE id=?",
                            (execution_id,)).fetchone()


@pytest.mark.parametrize("mode", ["hung", "returns"])
def test_worker_exits_once_its_run_has_ended(tmp_path, mode):
    home = tmp_path / "home"
    claim = _claimed_payload(home)
    marker = tmp_path / "agent.marker"
    started = time.monotonic()
    try:
        worker = subprocess.run(
            [sys.executable, "-c", _WORKER, claim["payload"], str(tmp_path / "exec.ready"),
             str(marker), mode],
            env=_env(home), cwd=_REPO, stdin=subprocess.DEVNULL, capture_output=True, text=True,
            timeout=90, check=False)
    except subprocess.TimeoutExpired:
        pytest.fail(f"worker still alive 90s after start ({mode}); its run row: "
                    f"{_execution(home, claim['execution_id'])}")
    elapsed = time.monotonic() - started

    status, error = _execution(home, claim["execution_id"])
    assert marker.exists(), (status, error, worker.returncode, worker.stderr[-3000:])
    # Exit 0 either way: run_one_job recorded the outcome (a failed run included).
    assert worker.returncode == 0, worker.stderr[-3000:]
    if mode == "hung":
        # The watchdog failed the run while the agent thread stayed blocked; the worker ends anyway.
        assert status == "failed" and "idle for" in error, (status, error, worker.stderr)
        assert elapsed < 60, elapsed
        # The forced exit drained the log queue first: its record, naming the stuck agent
        # thread, reached the profile's log.
        log = (home / "logs" / "errors.log").read_text()
        assert "forcing exit 0" in log and "run_conversation" in log, log[-3000:]
    else:
        # A run that ends normally keeps the normal interpreter exit: atexit cleanup runs.
        assert status == "completed", (status, error, worker.stderr)
        assert Path(str(marker) + ".atexit").read_text() == "ran"
