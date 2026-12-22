"""A Browser Use harness daemon lives as long as the session that drove it.

The daemon outlives every browser_exec call on purpose (the session's tab and page state live in
it), so something must end it when the session ends. These tests drive the real ``browser_exec``
against a stand-in harness CLI that spawns a real detached stand-in daemon (own session, spawn tag,
published pid file) and stops it on ``--reload`` the way browser-harness does.
"""

import asyncio
import json
import os
import subprocess
import sys
import textwrap
from pathlib import Path
from types import SimpleNamespace

import psutil
import pytest

from hermes_cli import process_identity
from tests.waiting import wait_until
from tools import browser_use_cli

# The fixture reaps stand-in daemons (real pids) the way the sibling owned-daemon tests do.
pytestmark = [pytest.mark.platforms("posix"), pytest.mark.live_system_guard_bypass]

_FAKE_HARNESS = textwrap.dedent('''
    import json, os, signal, subprocess, sys, time
    from pathlib import Path

    pid_file = Path(os.environ["BH_RUNTIME_DIR"]) / f"bu-{os.environ.get('BU_NAME', 'default')}.pid"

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
        daemon = subprocess.Popen([sys.executable, "-m", "browser_harness.daemon"], cwd=os.environ["STANDIN_ROOT"],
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
    root = tmp_path / "pkgroot"
    (root / "browser_harness").mkdir(parents=True)
    (root / "browser_harness" / "__init__.py").write_text("", encoding="utf-8")
    (root / "browser_harness" / "daemon.py").write_text("import time\ntime.sleep(300)\n", encoding="utf-8")
    cli = tmp_path / "fake_harness.py"
    cli.write_text(_FAKE_HARNESS, encoding="utf-8")
    runtime = tmp_path / "runtime"
    runtime.mkdir()
    env = {**os.environ, "BH_RUNTIME_DIR": str(runtime), "BH_RUNTIME_DIR_SHARED": "1", "STANDIN_ROOT": str(root),
           **process_identity.spawn_env("browser-harness-daemon")}  # the daemon names this process as spawner
    monkeypatch.setattr(browser_use_cli, "_find_cli", lambda: [sys.executable, str(cli)])
    monkeypatch.setattr(browser_use_cli, "_base_subprocess_env", lambda: dict(env))
    monkeypatch.setattr(browser_use_cli, "_route_exec_current", lambda e, *_a: (dict(e), None, False, 0))
    monkeypatch.setattr(browser_use_cli, "_driven_daemons", {})
    monkeypatch.setattr(browser_use_cli, "_daemon_drivers", {})
    monkeypatch.setattr(browser_use_cli, "_left_daemons", {})
    monkeypatch.setattr(browser_use_cli, "_owned_daemon_groups", {})
    monkeypatch.setattr(browser_use_cli, "own_process_groups", lambda pgids: None)  # the supervisor is not under test
    monkeypatch.setattr(browser_use_cli, "register_child", lambda pid, purpose: None)
    spawned = []

    def exec_as(task_id, session=""):
        result = browser_use_cli.browser_exec("print('hi')", session=session, task_id=task_id)
        assert '"success": true' in result, result
        pid = int(json.loads(result)["output"])
        spawned.append(pid)
        return pid

    exec_as.env = env  # what the next spawned daemon inherits
    yield exec_as
    for pid in spawned:
        try:
            os.kill(pid, 9)  # windows-footgun: ok — posix-marked test
        except (ProcessLookupError, PermissionError):
            pass


def test_closing_the_session_stops_the_daemon_it_drove(harness):
    pid = harness("session-a")
    assert _alive(pid)

    browser_use_cli.stop_session_daemons({"session-a"})

    wait_until(lambda: not _alive(pid), timeout=15, what="the closed session's daemon to stop")
    assert browser_use_cli._daemon_drivers == {}


def test_a_daemon_another_open_session_drives_survives_until_its_last_driver_closes(harness):
    pid = harness("pippa-1", session="bolpippa")
    assert harness("pippa-2", session="bolpippa") == pid  # one daemon, two sessions

    browser_use_cli.stop_session_daemons({"pippa-1"})
    assert _alive(pid)
    assert harness("pippa-2", session="bolpippa") == pid  # still the same daemon, still driving

    browser_use_cli.stop_session_daemons({"pippa-2"})
    wait_until(lambda: not _alive(pid), timeout=15, what="the last driver's close to stop the daemon")


def test_per_turn_browser_cleanup_leaves_the_daemon_of_an_open_session(harness):
    """cleanup_browser runs at the end of every turn (non-headed mode); the session goes on."""
    from browser.session_lifecycle import cleanup_browser
    pid = harness("session-a")

    cleanup_browser("session-a")

    assert _alive(pid)
    assert harness("session-a") == pid  # the next turn's call reaches the same daemon


def test_closing_a_session_never_touches_a_daemon_it_did_not_drive(harness):
    pid = harness("session-a")

    browser_use_cli.stop_session_daemons({"some-other-session", "", None})

    assert _alive(pid)


def test_the_next_browser_exec_after_a_stop_respawns_a_working_daemon(harness):
    old = harness("session-a")
    browser_use_cli.stop_session_daemons({"session-a"})
    wait_until(lambda: not _alive(old), timeout=15, what="the daemon to stop")

    new = harness("session-a")  # same task again: a fresh daemon answers

    assert new != old and _alive(new)
    browser_use_cli.stop_session_daemons({"session-a"})
    wait_until(lambda: not _alive(new), timeout=15, what="the respawned daemon to stop with its session")


def _agent_after_turns(session_id, *task_ids):
    """An agent whose turns ran under ``task_ids``, bound by the real turn-identity code (what
    run_conversation does at the start of every turn)."""
    from agent.turn_context import _bind_turn_identity
    agent = SimpleNamespace(session_id=session_id)
    for task_id in task_ids:
        _bind_turn_identity(agent, task_id, None, None, None, None)
    return agent


@pytest.mark.parametrize("session_id, task_ids", [
    ("sid-1", ("sid-1",)),                                    # gateway turn: task_id == session id
    ("sid-2", ("sid-2", "sid-2-after-compression")),          # a session id rotated by compression
    ("cron_job_2026", ("cron:job:5f3a",)),                    # cron teardown: its own task id
    ("child-session", ("subagent-0-ab12",)),                  # delegated child: task id != session id
])
def test_closing_an_agent_stops_the_daemons_of_the_tasks_its_turns_ran_under(harness, session_id, task_ids):
    """AIAgent.close() -> _close_task_resources stops by the agent's own turn task ids only."""
    from agent.client_lifecycle import ClientLifecycleMixin
    mine = [harness(task) for task in task_ids]
    other = harness("other-session", session="other")  # its own BU_NAME
    agent = _agent_after_turns(session_id, *task_ids)

    ClientLifecycleMixin._close_task_resources(agent, session_id)

    for pid in set(mine):
        wait_until(lambda pid=pid: not _alive(pid), timeout=15, what="the closed agent's daemon to stop")
    assert _alive(other)


def test_a_temporary_agent_on_the_live_session_id_never_stops_the_sessions_daemon(harness):
    """Gateway hygiene and /compress build a temporary agent with the live session's id (in-place
    compaction) that never runs a turn; closing it must leave the daemon the session still drives."""
    from agent.client_lifecycle import ClientLifecycleMixin
    pid = harness("live-sid")  # a gateway turn drives browser_exec with task_id == session id
    temporary = SimpleNamespace(session_id="live-sid")  # no _process_owner_task_ids: no turn ever ran

    ClientLifecycleMixin._close_task_resources(temporary, "live-sid")

    assert _alive(pid)
    ClientLifecycleMixin._close_task_resources(_agent_after_turns("live-sid", "live-sid"), "live-sid")
    wait_until(lambda: not _alive(pid), timeout=15, what="the live session's own close to stop its daemon")


def _tag(install=None, spawner_pid=None, spawner_create=None):
    """A HERMES_SPAWN value as another spawner would have stamped it."""
    me = process_identity.parse_spawn_tag(process_identity.build_spawn_tag("browser-harness-daemon"))
    create = me.spawner_create if spawner_create is None else spawner_create
    return f"v1:{install or me.install}:{me.purpose}:{spawner_pid or me.spawner_pid}:{create:.3f}"


@pytest.fixture
def living_maker():
    """Another live process of this install: the maker of a daemon we did not start."""
    proc = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(300)"], stdin=subprocess.DEVNULL)
    yield proc, process_identity.process_birth(psutil.Process(proc.pid))
    proc.kill()
    proc.wait(timeout=10)


@pytest.mark.parametrize("origin", ["untagged", "another install", "a living maker"])
def test_a_session_close_leaves_a_daemon_that_is_not_ours_to_stop(harness, living_maker, origin):
    """Harness dirs are per profile and the default BU_NAME is shared: a session can drive a daemon a
    user's own CLI, another release or a still running sibling process started."""
    maker, born = living_maker
    if origin == "untagged":
        harness.env.pop(process_identity.SPAWN_ENV_VAR)
    else:
        harness.env[process_identity.SPAWN_ENV_VAR] = (
            _tag(install="0" * 12) if origin == "another install" else _tag(spawner_pid=maker.pid, spawner_create=born))
    pid = harness("session-a")
    browser_use_cli._owned_daemon_groups.clear()  # not handed to our supervisor

    browser_use_cli.stop_session_daemons({"session-a"})

    assert _alive(pid)
    assert browser_use_cli._daemon_drivers == {}


@pytest.mark.parametrize("maker_fate", ["exited", "pid reused"])
def test_a_session_close_stops_a_daemon_whose_maker_of_this_install_is_gone(harness, living_maker, maker_fate):
    maker, born = living_maker
    if maker_fate == "exited":
        maker.kill()
        maker.wait(timeout=10)
    else:  # the pid answers again, but it is another process: born later than the tag says
        born -= 1000
    harness.env[process_identity.SPAWN_ENV_VAR] = _tag(spawner_pid=maker.pid, spawner_create=born)
    pid = harness("session-a")

    browser_use_cli.stop_session_daemons({"session-a"})

    wait_until(lambda: not _alive(pid), timeout=15, what="the dead maker's daemon to stop")


def test_a_process_exit_stops_its_own_daemon_and_leaves_a_living_siblings(harness, living_maker):
    maker, born = living_maker
    mine = harness("session-a")
    harness.env[process_identity.SPAWN_ENV_VAR] = _tag(spawner_pid=maker.pid, spawner_create=born)
    theirs = harness("session-b", session="sibling")

    browser_use_cli.release_harness_daemons()

    wait_until(lambda: not _alive(mine), timeout=15, what="our own daemon to stop at exit")
    assert _alive(theirs)


def test_a_backend_switch_stops_a_daemon_a_living_sibling_of_this_install_started(harness, living_maker):
    """After /browser connect|disconnect no daemon may keep driving the old browser."""
    maker, born = living_maker
    harness.env[process_identity.SPAWN_ENV_VAR] = _tag(spawner_pid=maker.pid, spawner_create=born)
    old = harness("session-a")
    browser_use_cli._owned_daemon_groups.clear()

    browser_use_cli.stop_harness_daemons()

    wait_until(lambda: not _alive(old), timeout=15, what="the switched-away daemon to stop")
    assert harness("session-a") != old


def test_a_backend_switch_refuses_a_foreign_daemon_instead_of_driving_the_old_browser(harness):
    """The harness reuses any live daemon whatever browser it is attached to, so one we may not stop
    must not be driven again after a switch: browser_exec says so until it is gone."""
    harness.env.pop(process_identity.SPAWN_ENV_VAR)
    foreign = harness("session-a")
    browser_use_cli._owned_daemon_groups.clear()

    browser_use_cli.stop_harness_daemons()
    refused = json.loads(browser_use_cli.browser_exec("print('hi')", task_id="session-a"))

    assert _alive(foreign)
    assert "left it running" in refused["error"], refused
    assert harness("session-a", session="elsewhere") != foreign  # another name works

    os.kill(foreign, 9)  # windows-footgun: ok — posix-marked test
    wait_until(lambda: not _alive(foreign), timeout=15, what="the foreign daemon to be gone")
    assert harness("session-a") != foreign


def test_browser_harness_dirs_of_a_test_never_point_at_the_users_config(tmp_path_factory):
    from tools.browser_harness_dirs import harness_pid_file

    pid_file = harness_pid_file(browser_use_cli._base_subprocess_env())

    assert pid_file.resolve().is_relative_to(tmp_path_factory.getbasetemp().resolve()), pid_file


def test_a_session_that_starts_driving_the_daemon_meanwhile_keeps_it(harness, monkeypatch):
    """The stop re-checks under the lock right before it reloads: a second session whose first
    browser_exec re-added itself in between must not lose the daemon it is using."""
    pid = harness("session-a", session="shared")
    real_lock = browser_use_cli._driven_daemons_lock

    class LateDriver:
        entered = 0

        def __enter__(self):
            type(self).entered += 1
            if type(self).entered == 2:  # the 1st entry picks candidates, the 2nd is the re-check: the late session lands first
                browser_use_cli._daemon_drivers.setdefault(next(iter(browser_use_cli._driven_daemons)), set()).add("late")
            return real_lock.__enter__()

        def __exit__(self, *exc):
            return real_lock.__exit__(*exc)

    monkeypatch.setattr(browser_use_cli, "_driven_daemons_lock", LateDriver())
    browser_use_cli.stop_session_daemons({"session-a"})

    assert _alive(pid)
    assert next(iter(browser_use_cli._daemon_drivers.values())) == {"late"}


def test_a_closed_viewer_session_stops_its_daemon_beside_the_soft_evict(harness):
    """The gateway owner ends a local session through _run_close_lifecycle: the cached agent is only
    soft-released there, so the daemon needs its own stop, with the ids the agent served."""
    from gateway.run_agent_cache import GatewayAgentCacheMixin
    from gateway.session_viewer_close import _run_close_lifecycle

    pid = harness("session-b")  # the compressed session's earlier task id
    other = harness("unrelated", session="other")  # its own BU_NAME, its own daemon
    agent = SimpleNamespace(session_id="session-b2", _process_owner_task_ids={"session-b", "session-b2"})
    runner = SimpleNamespace(_agent_cache={"route": (agent, "sig")}, _agent_cache_lock=None,
                             _evict_cached_agent_at_boundary=lambda key: None)
    runner._spawn_release_thread = lambda target, args, name, **_kw: target(*args)
    runner._stop_session_browser_daemons = lambda *a: GatewayAgentCacheMixin._stop_session_browser_daemons(runner, *a)
    authority = SimpleNamespace(runner=runner)

    asyncio.run(_run_close_lifecycle(authority, SimpleNamespace(route="route"), "session-b2", "cli", "cli_close"))

    wait_until(lambda: not _alive(pid), timeout=15, what="the closed session's daemon to stop")
    assert _alive(other)


def test_a_killed_managed_worker_takes_its_daemon_with_it(tmp_path):
    """A managed worker's daemon is owned like any process's: a SIGKILLed worker (no atexit) must not
    leave it behind for the owner to find. End to end through the real owner-death supervisor."""
    pkg = tmp_path / "pkgroot" / "browser_harness"
    pkg.mkdir(parents=True)
    (pkg / "__init__.py").write_text("", encoding="utf-8")
    (pkg / "daemon.py").write_text("import time\ntime.sleep(300)\n", encoding="utf-8")
    runtime = tmp_path / "runtime"
    runtime.mkdir()
    worker_src = (
        "import json, subprocess, sys, time\n"
        "from agent import runtime_session_store\n"
        "from tools import browser_use_cli\n"
        "runtime_session_store._worker_process = True\n"  # what a registered managed worker is
        f"d = subprocess.Popen([sys.executable, '-m', 'browser_harness.daemon'], cwd={str(tmp_path / 'pkgroot')!r},"
        " stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, start_new_session=True,"
        " env=browser_use_cli._base_subprocess_env())\n"
        f"open({str(runtime / 'bu-default.pid')!r}, 'w', encoding='utf-8').write(json.dumps({{'pid': d.pid}}))\n"  # windows-footgun: ok — a write
        f"assert browser_use_cli._own_harness_daemon({{'BH_RUNTIME_DIR': {str(runtime)!r}}}) is True\n"
        "print(d.pid, flush=True)\n"
        "time.sleep(300)\n"
    )
    env = dict(os.environ, HERMES_HOME=str(tmp_path / "home"), PYTHONPATH=str(Path(__file__).resolve().parents[2]))
    worker = subprocess.Popen([sys.executable, "-c", worker_src], env=env, stdin=subprocess.DEVNULL,
                              stdout=subprocess.PIPE, text=True)
    daemon_pid = None
    try:
        daemon_pid = int(worker.stdout.readline())
        worker.kill()
        worker.wait(timeout=10)
        wait_until(lambda: not _alive(daemon_pid), timeout=15,
                   what="the daemon to die with the kill -9'd managed worker that drove it")
    finally:
        if daemon_pid is not None:
            try:
                os.killpg(daemon_pid, 9)  # windows-footgun: ok — posix-marked test
            except (ProcessLookupError, PermissionError):
                pass
        if worker.poll() is None:
            worker.kill()
        worker.wait(timeout=10)
