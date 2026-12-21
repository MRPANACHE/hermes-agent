"""A Browser Use harness daemon lives as long as the session that drove it.

The daemon outlives every browser_exec call on purpose (the session's tab and page state live in
it), so something must end it when the session ends. These tests drive the real ``browser_exec``
against a stand-in harness CLI that spawns a real detached stand-in daemon and stops it on
``--reload`` the way browser-harness does; a second real Python process is the other Hermes of the
same profile that shares the default daemon.
"""

import json
import os
import subprocess
import sys
import textwrap
from pathlib import Path
from types import SimpleNamespace

import pytest

from hermes_constants import get_hermes_home
from tests.waiting import wait_until
from tools import browser_use_cli

pytestmark = [pytest.mark.platforms("posix"), pytest.mark.live_system_guard_bypass]

_FAKE_HARNESS = textwrap.dedent('''
    import json, os, signal, subprocess, sys, time
    from pathlib import Path

    pid_file = Path(os.environ["STANDIN_RUNTIME"]) / f"bu-{os.environ.get('BU_NAME', 'default')}.pid"

    def live_pid():
        try:
            pid = int(json.loads(pid_file.read_text())["pid"])
            os.kill(pid, 0)
            return pid
        except (OSError, ValueError, KeyError):
            return None

    if sys.argv[1:] == ["--reload"]:
        pid = live_pid()
        if pid:
            os.killpg(pid, signal.SIGTERM)
            pid_file.unlink(missing_ok=True)
        sys.exit(0)
    pid = live_pid()
    if pid is None:
        daemon = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(300)"],
                                  stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                  start_new_session=True)
        pid_file.write_text(json.dumps({"pid": daemon.pid, "started": 1}))
        pid = daemon.pid
    sys.stdin.read()
    hold = float(os.environ.get("FAKE_HOLD_S", "0"))
    if hold:
        time.sleep(hold)  # a call in flight: it needs the daemon it started on until it returns
        if live_pid() != pid:
            print("daemon gone mid-call", file=sys.stderr)
            sys.exit(3)
    print(pid)
''')


def _alive(pid: int) -> bool:
    try:
        os.killpg(pid, 0)  # windows-footgun: ok — posix-marked test
    except (ProcessLookupError, PermissionError):
        return False
    return True


@pytest.fixture
def harness(tmp_path, monkeypatch):
    cli = tmp_path / "fake_harness.py"
    cli.write_text(_FAKE_HARNESS, encoding="utf-8")
    runtime = tmp_path / "runtime"
    runtime.mkdir()
    env = {**os.environ, "STANDIN_RUNTIME": str(runtime), "BH_RUNTIME_DIR": str(runtime), "BH_RUNTIME_DIR_SHARED": "1"}
    monkeypatch.setattr(browser_use_cli, "_find_cli", lambda: [sys.executable, str(cli)])
    monkeypatch.setattr(browser_use_cli, "_base_subprocess_env", lambda: dict(env))
    monkeypatch.setattr(browser_use_cli, "_route_backend", lambda *_a, **_k: None)
    monkeypatch.setattr(browser_use_cli, "_driven_daemons", set())
    monkeypatch.setattr(browser_use_cli, "_daemon_drivers", {})
    spawned = []

    def exec_as(task_id, session=""):
        result = browser_use_cli.browser_exec("print('hi')", session=session, task_id=task_id)
        assert '"success": true' in result, result
        pid = int(json.loads(result)["output"])
        spawned.append(pid)
        return pid

    exec_as.cli, exec_as.runtime = cli, runtime
    yield exec_as
    for pid in spawned:
        try:
            os.kill(pid, 9)  # windows-footgun: ok — posix-marked test
        except (ProcessLookupError, PermissionError):
            pass


def _agent_after_turns(*task_ids):
    return SimpleNamespace(_process_owner_task_ids=set(task_ids))


def _close(agent, session_id):
    from agent.client_lifecycle import ClientLifecycleMixin
    ClientLifecycleMixin._close_task_resources(agent, session_id)


def test_closing_the_session_stops_the_daemon_it_drove(harness):
    pid = harness("session-a")
    assert _alive(pid)

    browser_use_cli.stop_session_daemons({"session-a"})

    wait_until(lambda: not _alive(pid), timeout=15, what="the closed session's daemon to stop")
    assert browser_use_cli._driven_daemons == set() and browser_use_cli._daemon_drivers == {}


def test_a_daemon_another_open_session_drives_survives_until_its_last_driver_closes(harness):
    pid = harness("pippa-1", session="shared")
    assert harness("pippa-2", session="shared") == pid  # one daemon, two sessions

    browser_use_cli.stop_session_daemons({"pippa-1"})
    assert _alive(pid)
    assert harness("pippa-2", session="shared") == pid

    browser_use_cli.stop_session_daemons({"pippa-2"})
    wait_until(lambda: not _alive(pid), timeout=15, what="the last driver's close to stop the daemon")


def test_closing_a_session_never_touches_a_daemon_it_did_not_drive(harness):
    pid = harness("session-a")

    browser_use_cli.stop_session_daemons({"some-other-session", "", None})

    assert _alive(pid)


def test_the_next_browser_exec_after_a_stop_respawns_a_working_daemon(harness):
    old = harness("session-a")
    browser_use_cli.stop_session_daemons({"session-a"})
    wait_until(lambda: not _alive(old), timeout=15, what="the daemon to stop")

    new = harness("session-a")

    assert new != old and _alive(new)
    browser_use_cli.stop_session_daemons({"session-a"})
    wait_until(lambda: not _alive(new), timeout=15, what="the respawned daemon to stop with its session")


@pytest.mark.parametrize("session_id, task_ids", [
    ("sid-1", ("sid-1",)),                                    # gateway turn: task_id == session id
    ("sid-2", ("sid-2", "sid-2-after-compression")),          # a session id rotated by compression
    ("cron_job_2026", ("cron:job:5f3a",)),                    # cron teardown: its own task id
    ("child-session", ("subagent-0-ab12",)),                  # delegated child: task id != session id
])
def test_closing_an_agent_stops_the_daemons_of_the_tasks_its_turns_ran_under(harness, session_id, task_ids):
    mine = [harness(task) for task in task_ids]
    other = harness("other-session", session="other")  # its own BU_NAME

    _close(_agent_after_turns(*task_ids), session_id)

    for pid in set(mine):
        wait_until(lambda pid=pid: not _alive(pid), timeout=15, what="the closed agent's daemon to stop")
    assert _alive(other)


def test_a_temporary_agent_on_the_live_session_id_never_stops_the_sessions_daemon(harness):
    """Gateway hygiene and /compress build a temporary agent with the live session's id that never runs
    a turn; closing it must leave the daemon the session still drives."""
    pid = harness("live-sid")

    _close(SimpleNamespace(), "live-sid")  # no _process_owner_task_ids: no turn ever ran

    assert _alive(pid)
    _close(_agent_after_turns("live-sid"), "live-sid")
    wait_until(lambda: not _alive(pid), timeout=15, what="the live session's own close to stop its daemon")


def test_a_session_that_starts_driving_the_daemon_meanwhile_keeps_it(harness, monkeypatch):
    """The stop re-checks under the lock right before it reloads: a second session whose first
    browser_exec re-added itself in between must not lose the daemon it is using."""
    pid = harness("session-a", session="shared")
    real_lock = browser_use_cli._driven_daemons_lock

    class LateDriver:
        entered = 0

        def __enter__(self):
            type(self).entered += 1
            if type(self).entered == 2:  # the 1st entry picks candidates, the 2nd is the re-check
                browser_use_cli._daemon_drivers.setdefault("shared", set()).add("late")
            return real_lock.__enter__()

        def __exit__(self, *exc):
            return real_lock.__exit__(*exc)

    monkeypatch.setattr(browser_use_cli, "_driven_daemons_lock", LateDriver())
    browser_use_cli.stop_session_daemons({"session-a"})

    assert _alive(pid)
    assert browser_use_cli._daemon_drivers["shared"] == {"late"}


# --- one daemon, two processes of one profile -------------------------------------------------------

_PEER = textwrap.dedent('''
    import json, os, sys
    from tools import browser_use_cli

    runtime, cli = sys.argv[1:3]
    env = dict(os.environ, STANDIN_RUNTIME=runtime, BH_RUNTIME_DIR=runtime, BH_RUNTIME_DIR_SHARED="1")
    browser_use_cli._find_cli = lambda: [sys.executable, cli]
    browser_use_cli._base_subprocess_env = lambda: dict(env)
    browser_use_cli._route_backend = lambda *_a, **_k: None
    print("ready", flush=True)
    sys.stdin.readline()                      # the test says when to drive
    result = json.loads(browser_use_cli.browser_exec("print('hi')", task_id="peer-session"))
    print(json.dumps({"ok": result.get("success"), "out": result.get("output"), "err": result.get("stderr")}),
          flush=True)
    command = sys.stdin.readline().strip()    # the test says how to leave
    if command == "exit":
        browser_use_cli.release_harness_daemons()  # a clean process exit (gateway shutdown, a worker's atexit)
    else:
        browser_use_cli.stop_session_daemons({"peer-session"})
    print("closed", flush=True)
''')


@pytest.fixture
def start_peer(harness, tmp_path):
    """A second Hermes process of the same profile, on the same stand-in harness."""
    script = tmp_path / "peer.py"
    script.write_text(_PEER, encoding="utf-8")
    peers = []

    def start(hold="0"):
        env = dict(os.environ, HERMES_HOME=str(get_hermes_home() / "other-profile"), FAKE_HOLD_S=hold,
                   PYTHONPATH=str(Path(__file__).resolve().parents[2]))
        peer = subprocess.Popen([sys.executable, str(script), str(harness.runtime), str(harness.cli)], env=env,
                                stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
        peers.append(peer)
        assert peer.stdout.readline().strip() == "ready"
        return peer

    yield start
    for peer in peers:
        peer.kill()
        peer.wait(timeout=10)


def _tell(peer, line):
    peer.stdin.write(line + "\n")
    peer.stdin.flush()


def _peer_says(peer, what):
    line = peer.stdout.readline().strip()
    assert line.startswith(what), line
    return line


def test_closing_one_session_never_breaks_a_call_in_flight_in_another_process(harness, start_peer):
    """Two processes of one profile share the default daemon. This one closes its last session while the
    other is mid-call on it: the daemon stays, the other's call returns, and the last to close stops it."""
    pid = harness("mine")
    peer = start_peer(hold="4")
    _tell(peer, "go")
    users = harness.runtime / "bu-default.users"
    wait_until(lambda: len(list(users.glob("*"))) == 2, timeout=15, what="the other process to register as a user")

    browser_use_cli.stop_session_daemons({"mine"})  # while the other's call is in flight

    answer = json.loads(_peer_says(peer, "{"))
    assert answer["ok"] is True and answer["out"].strip() == str(pid), answer
    assert _alive(pid)
    _tell(peer, "close")
    _peer_says(peer, "closed")
    wait_until(lambda: not _alive(pid), timeout=15, what="the last process to close to stop the daemon")


def test_an_idle_session_in_another_process_keeps_the_daemon_too(harness, start_peer):
    pid = harness("mine")
    peer = start_peer()
    _tell(peer, "go")
    _peer_says(peer, "{")  # its call is done; its session is open and idle

    browser_use_cli.stop_session_daemons({"mine"})

    assert _alive(pid)  # the other process's page state is not ours to drop
    _tell(peer, "close")
    _peer_says(peer, "closed")
    wait_until(lambda: not _alive(pid), timeout=15, what="the other process, now the last, to stop the daemon")


def test_a_dead_process_does_not_keep_a_daemon_alive(harness, start_peer):
    pid = harness("mine")
    peer = start_peer()
    _tell(peer, "go")
    _peer_says(peer, "{")
    peer.kill()  # SIGKILL: its marker stays behind
    peer.wait(timeout=10)

    browser_use_cli.stop_session_daemons({"mine"})

    wait_until(lambda: not _alive(pid), timeout=15, what="a stale marker of a dead process to be ignored")
    assert not list((harness.runtime / "bu-default.users").glob("*"))


def test_a_peer_of_another_profile_home_still_sees_the_shared_daemon(harness):
    """The marker sits beside the daemon's pid file (the harness runtime dir), not under this profile's
    HERMES_HOME: the default BU_NAME is shared by every profile of the user."""
    harness("mine")

    assert (harness.runtime / "bu-default.users" / str(os.getpid())).exists()
    assert not (Path(get_hermes_home()) / "cache" / "browser-use" / "users").exists()


def test_a_peer_that_exits_cleanly_never_breaks_this_process_call_in_flight(harness, start_peer, monkeypatch):
    """The clean-exit path (cleanup_all_browsers -> release_harness_daemons) used to reload every daemon the
    exiting process drove: a finished worker broke the gateway's running call. Now it leaves it."""
    import threading
    peer = start_peer()
    _tell(peer, "go")
    pid = int(json.loads(_peer_says(peer, "{"))["out"])  # the peer spawned the daemon and drove it
    base_env = browser_use_cli._base_subprocess_env
    monkeypatch.setattr(browser_use_cli, "_base_subprocess_env", lambda: {**base_env(), "FAKE_HOLD_S": "4"})
    mine = {}
    caller = threading.Thread(target=lambda: mine.update(result=json.loads(
        browser_use_cli.browser_exec("print('hi')", task_id="mine"))))
    caller.start()
    wait_until(lambda: len(list((harness.runtime / "bu-default.users").glob("*"))) == 2, timeout=15,
               what="this process to register as a user of the daemon")

    _tell(peer, "exit")  # the peer leaves while our call is in flight
    _peer_says(peer, "closed")
    caller.join(timeout=30)

    assert mine["result"]["success"] is True and mine["result"]["output"].strip() == str(pid), mine
    assert _alive(pid)
    browser_use_cli.release_harness_daemons()  # now the last one out
    wait_until(lambda: not _alive(pid), timeout=15, what="the last process to leave to stop the daemon")
