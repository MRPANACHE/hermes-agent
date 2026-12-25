"""A restart-safe cron worker exits once its run has ended, even when a thread never returns.

On this line the agent of a cron job does not run in the worker: ``run_job`` hands it to the
profile's gateway (``cron.scheduler_authority.run_canonical_job``) and the worker only polls the
receipt. What can still outlive the run in the worker is a non-daemon thread (a script job's
helper, an abandoned executor thread): interpreter exit joins it forever, and the worker then
holds the profile's ``state.db`` and its ``hermes-worker-cron-*`` scope until someone kills it.

Both cases drive the real ``python -m cron.scheduler --external-worker-file`` entry point on a
real claim; only the hand-off to the gateway (``run_canonical_job``) is faked, so nothing leaves
the process and no gateway is started.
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

payload, ack, marker, mode = sys.argv[1:5]

import cron.scheduler_worker_exit as worker_exit
worker_exit.EXIT_GRACE_SECONDS = 1.0

import cron.scheduler_authority as authority


def stuck_agent():
    threading.Event().wait()  # never returns: interpreter exit joins it


def run_canonical_job(job, **_kwargs):
    Path(marker).write_text("job handed to the gateway")
    if mode == "hung":
        threading.Thread(target=stuck_agent, name="stuck-agent", daemon=False).start()
    return True, "# Cron Job: stuck\\n\\nok\\n", "ok", None


authority.run_canonical_job = run_canonical_job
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
    # The run itself succeeded in both cases.
    assert worker.returncode == 0, worker.stderr[-3000:]
    assert status == "completed", (status, error, worker.stderr[-3000:])
    if mode == "hung":
        # The worker ends anyway, well before the 90 s the test allows.
        assert elapsed < 60, elapsed
        # The forced exit drained the log queue first: its record, naming the stuck thread,
        # reached the profile's log.
        log = (home / "logs" / "errors.log").read_text()
        assert "forcing exit 0" in log and "stuck_agent" in log, log[-3000:]
    else:
        # A run that ends normally keeps the normal interpreter exit: atexit cleanup runs.
        assert Path(str(marker) + ".atexit").read_text() == "ran"
