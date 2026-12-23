"""Contract tests for profile-owned direct-command Kanban workers."""

from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import time
from pathlib import Path

import pytest

from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_dispatch as kbd


SUPERVISOR = [sys.executable, "-P", "-m", "hermes_cli.kanban_command_worker"]


def _make_task(*, assignee: str = "engine", max_runtime_seconds: int | None = None):
    return kb.Task(
        id="t_worker_cmd",
        title="worker command",
        body="card text must not become command argv",
        assignee=assignee,
        status="running",
        priority=0,
        created_by="test",
        created_at=1,
        started_at=None,
        completed_at=None,
        workspace_kind="dir",
        workspace_path=None,
        claim_lock="lock",
        claim_expires=None,
        tenant=None,
        current_run_id=7,
        max_runtime_seconds=max_runtime_seconds,
    )


def _write_profile(root: Path, name: str, config_body: str) -> None:
    profile = root / "profiles" / name
    profile.mkdir(parents=True, exist_ok=True)
    profile.joinpath("config.yaml").write_text(config_body, encoding="utf-8")


@pytest.fixture()
def spawn_env(monkeypatch, tmp_path):
    root = tmp_path / ".hermes"
    root.mkdir()
    root.joinpath("config.yaml").write_text("{}\n", encoding="utf-8")
    monkeypatch.setenv("HERMES_HOME", str(root))

    captured: dict = {}

    class FakeProc:
        pid = 4242

    def fake_popen(cmd, *args, **kwargs):
        captured["cmd"] = list(cmd)
        captured["kwargs"] = kwargs
        captured["env"] = dict(kwargs.get("env") or {})
        return FakeProc()

    monkeypatch.setattr(kbd, "_retag_legacy_worker_sessions", lambda _root: None)
    monkeypatch.setattr(subprocess, "Popen", fake_popen)
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    return root, workspace, captured


def test_profile_command_argv_is_literal_and_replaces_only_native_worker(
    spawn_env, monkeypatch, tmp_path
):
    root, workspace, captured = spawn_env
    monkeypatch.setenv("WORKER_COMMAND_SECRET", "host-secret-must-not-leak")
    _write_profile(
        root,
        "engine",
        "worker:\n  command:\n    - /home/david/bin/codex-sub\n"
        "    - luna\n    - --\n    - fixed instruction; read HERMES_KANBAN_TASK_ID\n",
    )

    executable = tmp_path / "codex-sub"
    executable.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    executable.chmod(0o755)
    (root / "profiles" / "engine" / "config.yaml").write_text(
        f"worker:\n  command:\n    - {executable}\n    - luna\n    - --\n    - fixed instruction; read HERMES_KANBAN_TASK_ID\n", encoding="utf-8"
    )
    task = _make_task()
    pid = kb._default_spawn(task, str(workspace), board="builds")

    assert pid == 4242
    assert captured["cmd"] == SUPERVISOR
    assert captured["kwargs"].get("shell", False) is False
    assert json.loads(captured["env"]["HERMES_KANBAN_WORKER_COMMAND"]) == [
        str(executable),
        "luna",
        "--",
        "fixed instruction; read HERMES_KANBAN_TASK_ID",
    ]
    assert captured["kwargs"]["cwd"] == str(workspace)
    assert captured["env"]["HERMES_KANBAN_TASK_ID"] == task.id
    assert captured["env"]["HERMES_KANBAN_TASK"] == task.id
    assert captured["env"]["HERMES_KANBAN_WORKSPACE"] == str(workspace)
    assert captured["env"]["HERMES_KANBAN_BOARD"] == "builds"
    assert captured["env"]["HERMES_KANBAN_RUN_ID"] == "7"
    assert captured["env"]["HERMES_KANBAN_WORKER_COMPLETION_MODE"] == "exit_code"


def test_direct_supervisor_env_restores_source_root_after_sanitization(
    spawn_env, monkeypatch, tmp_path
):
    root, workspace, captured = spawn_env
    repo_root = str(Path(__file__).parents[2].resolve())
    user_pythonpath = str(tmp_path / "user-pythonpath")
    monkeypatch.setenv(
        "PYTHONPATH", os.pathsep.join((repo_root, user_pythonpath))
    )
    _write_profile(
        root,
        "engine",
        "worker:\n  command:\n    - /bin/echo\n",
    )

    kb._default_spawn(_make_task(), str(workspace))

    assert captured["cmd"] == SUPERVISOR
    pythonpath = captured["env"]["PYTHONPATH"].split(os.pathsep)
    assert pythonpath == [repo_root, user_pythonpath]
    assert pythonpath.count(repo_root) == 1
    assert pythonpath.count(user_pythonpath) == 1


def test_profile_command_self_reported_completion_mode_reaches_supervisor(
    spawn_env,
):
    root, workspace, captured = spawn_env
    _write_profile(
        root,
        "engine",
        "worker:\n  command:\n    - /bin/echo\n"
        "  completion_mode: self_reported\n",
    )

    kb._default_spawn(_make_task(), str(workspace))

    assert captured["env"]["HERMES_KANBAN_WORKER_COMPLETION_MODE"] == "self_reported"


def test_profile_command_completion_mode_ignores_root_config(spawn_env):
    root, workspace, captured = spawn_env
    root.joinpath("config.yaml").write_text(
        "worker:\n  completion_mode: self_reported\n", encoding="utf-8"
    )
    _write_profile(
        root,
        "engine",
        "worker:\n  command:\n    - /bin/echo\n",
    )

    kb._default_spawn(_make_task(), str(workspace))

    assert captured["env"]["HERMES_KANBAN_WORKER_COMPLETION_MODE"] == "exit_code"


def test_profile_command_config_accepts_utf8_bom(spawn_env):
    root, workspace, captured = spawn_env
    profile = root / "profiles" / "engine"
    profile.mkdir(parents=True)
    profile.joinpath("config.yaml").write_bytes(
        b"\xef\xbb\xbfworker:\n  command:\n    - /bin/echo\n"
    )

    kb._default_spawn(_make_task(), str(workspace))

    assert captured["env"]["HERMES_KANBAN_WORKER_COMMAND"] == '["/bin/echo"]'


def test_profile_command_selected_backend_failure_is_not_native_fallback(tmp_path, monkeypatch):
    from hermes_cli import config_backend

    def unavailable(_path):
        raise config_backend.ConfigBackendUnavailable("fixture backend unavailable")

    monkeypatch.setattr(config_backend, "read_config_doc", unavailable)
    with pytest.raises(RuntimeError, match="worker.command.*unreadable"):
        kb._resolve_worker_config(str(tmp_path))


@pytest.mark.parametrize("value", ["unknown", "", "7", "null"])
def test_profile_command_unknown_completion_mode_fails_closed(
    spawn_env, value,
):
    root, workspace, captured = spawn_env
    _write_profile(
        root,
        "engine",
        "worker:\n  command:\n    - /bin/echo\n"
        f"  completion_mode: {value}\n",
    )

    with pytest.raises(RuntimeError, match="completion_mode"):
        kb._default_spawn(_make_task(), str(workspace))
    assert "cmd" not in captured


def test_profile_command_does_not_expand_environment_references(spawn_env, monkeypatch):
    root, workspace, captured = spawn_env
    monkeypatch.setenv("WORKER_COMMAND_SECRET", "host-secret-must-not-leak")
    _write_profile(
        root,
        "engine",
        "worker:\n  command:\n    - /bin/echo\n"
        "    - '${WORKER_COMMAND_SECRET}'\n"
        "    - '$WORKER_COMMAND_SECRET'\n"
        "    - '\\${WORKER_COMMAND_SECRET}'\n",
    )

    kb._default_spawn(_make_task(), str(workspace))

    assert json.loads(captured["env"]["HERMES_KANBAN_WORKER_COMMAND"]) == [
        "/bin/echo",
        "${WORKER_COMMAND_SECRET}",
        "$WORKER_COMMAND_SECRET",
        "\\${WORKER_COMMAND_SECRET}",
    ]


def test_profile_without_command_keeps_native_agent_argv(spawn_env):
    root, workspace, captured = spawn_env
    _write_profile(root, "engine", "toolsets:\n  - hermes-cli\n")

    kb._default_spawn(_make_task(), str(workspace))

    assert captured["cmd"] != SUPERVISOR
    # Agent workers now submit through the native owner-authority client;
    # direct commands still use the separate command-worker supervisor.
    assert captured["cmd"][1:] == ["-P", "-m", "hermes_cli.kanban_worker_client"]
    assert captured["env"]["HERMES_KANBAN_TASK"] == "t_worker_cmd"
    assert captured["env"]["HERMES_HOME"] == str(root / "profiles" / "engine")


@pytest.mark.parametrize("profile_env", ["", "PROFILE_OWNED_SETTING=profile-value\n"])
def test_profile_without_command_uses_isolated_native_owner_client_environment(
    spawn_env, monkeypatch, profile_env
):
    root, workspace, captured = spawn_env
    _write_profile(root, "engine", "toolsets:\n  - hermes-cli\n")
    (root / "profiles" / "engine" / ".env").write_text(profile_env, encoding="utf-8")
    monkeypatch.setenv("OPENAI_API_KEY", "native-worker-secret")
    monkeypatch.setenv("NATIVE_WORKER_SENTINEL", "preserve-me")
    host_lock_dir = str(root / "locks")
    monkeypatch.setenv("HERMES_GATEWAY_LOCK_DIR", host_lock_dir)

    kb._default_spawn(_make_task(), str(workspace))

    assert "OPENAI_API_KEY" not in captured["env"]
    assert "NATIVE_WORKER_SENTINEL" not in captured["env"]
    assert captured["cmd"][1:] == ["-P", "-m", "hermes_cli.kanban_worker_client"]
    assert captured["env"]["HERMES_HOME"] == str(root / "profiles" / "engine")
    assert captured["env"]["HERMES_GATEWAY_LOCK_DIR"] == host_lock_dir


@pytest.mark.parametrize(
    "declared, message",
    [
        ('worker:\n  command: "/bin/worker --flag"\n', "argv"),
        ("worker:\n  command:\n    - ./run.sh\n", "absolute"),
        ("worker:\n  command:\n    - worker\n", "absolute"),
        ("worker:\n  command:\n    - /bin/worker\n    - 7\n", "argv"),
    ],
)
def test_invalid_or_untrusted_command_fails_closed(spawn_env, declared, message):
    root, workspace, captured = spawn_env
    _write_profile(root, "engine", declared)

    with pytest.raises(RuntimeError, match=message):
        kb._default_spawn(_make_task(), str(workspace))
    assert "cmd" not in captured


def test_root_config_command_is_not_assignee_config(spawn_env):
    root, workspace, captured = spawn_env
    root.joinpath("config.yaml").write_text(
        "worker:\n  command:\n    - /bin/echo\n", encoding="utf-8"
    )

    with pytest.raises(RuntimeError, match="named profile"):
        kb._default_spawn(_make_task(assignee="default"), str(workspace))
    assert "cmd" not in captured


def test_missing_absolute_executable_fails_closed(spawn_env):
    root, workspace, captured = spawn_env
    _write_profile(
        root,
        "engine",
        f"worker:\n  command:\n    - {workspace / 'missing-worker'}\n",
    )

    with pytest.raises(RuntimeError, match="missing or not executable"):
        kb._default_spawn(_make_task(), str(workspace))
    assert "cmd" not in captured


def test_command_environment_is_sanitized_but_keeps_routing_context(
    spawn_env, monkeypatch
):
    root, workspace, captured = spawn_env
    _write_profile(root, "engine", "worker:\n  command:\n    - /bin/echo\n")
    monkeypatch.setenv("OPENAI_API_KEY", "parent-openai-secret")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "parent-anthropic-secret")
    monkeypatch.setenv("AUXILIARY_VISION_API_KEY", "parent-aux-secret")
    monkeypatch.setenv("GATEWAY_RELAY_SECRET", "parent-relay-secret")
    monkeypatch.setenv("GH_TOKEN", "parent-gh-secret")
    monkeypatch.setenv("HERMES_KANBAN_TASK", "stale-card-from-parent")

    kb._default_spawn(_make_task(), str(workspace), board="builds")

    env = captured["env"]
    for key in (
        "OPENAI_API_KEY",
        "ANTHROPIC_API_KEY",
        "AUXILIARY_VISION_API_KEY",
        "GATEWAY_RELAY_SECRET",
        "GH_TOKEN",
    ):
        assert key not in env
    assert env["HOME"]
    assert env["PATH"]
    assert env["HERMES_PROFILE"] == "engine"
    assert env["HERMES_KANBAN_TASK_ID"] == "t_worker_cmd"
    assert env["HERMES_KANBAN_TASK"] == "t_worker_cmd"
    assert env["HERMES_KANBAN_WORKSPACE"] == str(workspace)


def test_supervisor_re_sanitizes_its_arbitrary_child_environment(
    monkeypatch, tmp_path
):
    from hermes_cli import kanban_command_worker as worker

    repo_root = str(Path(__file__).parents[2].resolve())
    user_pythonpath = str(tmp_path / "user-pythonpath")
    monkeypatch.setenv(
        "PYTHONPATH", os.pathsep.join((repo_root, user_pythonpath))
    )
    monkeypatch.setenv("OPENAI_API_KEY", "parent-openai-secret")
    monkeypatch.setenv("GATEWAY_RELAY_SECRET", "parent-relay-secret")
    monkeypatch.setenv("HERMES_KANBAN_WORKER_COMMAND", "[\"/bin/echo\"]")
    monkeypatch.setenv("HERMES_KANBAN_WORKER_COMPLETION_MODE", "self_reported")
    monkeypatch.setenv("HERMES_KANBAN_TASK_ID", "t_worker_cmd")
    monkeypatch.setenv("HERMES_KANBAN_WORKSPACE", "/workspace")

    env = worker._child_env()

    assert "OPENAI_API_KEY" not in env
    assert "GATEWAY_RELAY_SECRET" not in env
    assert "HERMES_KANBAN_WORKER_COMMAND" not in env
    assert "HERMES_KANBAN_WORKER_COMPLETION_MODE" not in env
    assert env["HERMES_KANBAN_TASK_ID"] == "t_worker_cmd"
    assert env["HERMES_KANBAN_WORKSPACE"] == "/workspace"
    pythonpath = env.get("PYTHONPATH", "").split(os.pathsep)
    assert repo_root not in pythonpath
    assert pythonpath.count(user_pythonpath) == 1


def test_supervisor_cannot_grant_worker_ownership_to_delegated_child(monkeypatch):
    from agent.delegation_context import DELEGATED_CHILD_ENV_MARKER, KANBAN_ENV_KEYS
    from hermes_cli import kanban_command_worker as worker

    fenced_root = str(kb.kanban_home())
    monkeypatch.setenv(DELEGATED_CHILD_ENV_MARKER, fenced_root)
    monkeypatch.setenv("HERMES_KANBAN_TASK", "assigned-parent-task")
    monkeypatch.setenv("HERMES_KANBAN_RUN_ID", "7")
    env = worker._child_env()

    assert env[DELEGATED_CHILD_ENV_MARKER] == fenced_root
    assert not any(key in env for key in KANBAN_ENV_KEYS)


@pytest.fixture()
def kanban_home(monkeypatch, tmp_path):
    home = tmp_path / ".hermes"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    kb.init_db()
    return home


def _claim_with_run(conn, task_id: str) -> int:
    task = kb.claim_task(conn, task_id, claimer=f"{kb._claimer_id().split(':', 1)[0]}:w0")
    assert task is not None
    row = conn.execute(
        "SELECT current_run_id FROM tasks WHERE id = ?", (task_id,)
    ).fetchone()
    return int(row["current_run_id"])


def _run_supervisor(home: Path, task_id: str, run_id: int, argv: list[str]):
    env = os.environ.copy()
    repo_root = str(Path(__file__).parents[2])
    env["PYTHONPATH"] = os.pathsep.join(
        part for part in (repo_root, env.get("PYTHONPATH", "")) if part
    )
    env.update(
        {
            "HERMES_HOME": str(home),
            "HERMES_KANBAN_DB": str(kb.kanban_db_path()),
            "HERMES_KANBAN_BOARD": "default",
            "HERMES_KANBAN_TASK_ID": task_id,
            "HERMES_KANBAN_TASK": task_id,
            "HERMES_KANBAN_RUN_ID": str(run_id),
            "HERMES_KANBAN_WORKER_COMMAND": json.dumps(argv),
        }
    )
    return subprocess.run(
        SUPERVISOR,
        check=False,
        cwd=str(Path(__file__).parents[2]),
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
    )


def _run_supervisor_mode(
    home: Path,
    task_id: str,
    run_id: int,
    argv: list[str],
    completion_mode: str,
):
    env = os.environ.copy()
    repo_root = str(Path(__file__).parents[2])
    env["PYTHONPATH"] = os.pathsep.join(
        part for part in (repo_root, env.get("PYTHONPATH", "")) if part
    )
    env.update(
        {
            "HERMES_HOME": str(home),
            "HERMES_KANBAN_DB": str(kb.kanban_db_path()),
            "HERMES_KANBAN_BOARD": "default",
            "HERMES_KANBAN_TASK_ID": task_id,
            "HERMES_KANBAN_TASK": task_id,
            "HERMES_KANBAN_RUN_ID": str(run_id),
            "HERMES_KANBAN_WORKER_COMMAND": json.dumps(argv),
            "HERMES_KANBAN_WORKER_COMPLETION_MODE": completion_mode,
        }
    )
    return subprocess.run(
        SUPERVISOR,
        check=False,
        cwd=str(Path(__file__).parents[2]),
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
    )


def _start_supervisor(
    home: Path,
    task_id: str,
    run_id: int,
    argv: list[str],
    *,
    completion_mode: str = "exit_code",
):
    env = os.environ.copy()
    repo_root = str(Path(__file__).parents[2])
    env["PYTHONPATH"] = os.pathsep.join(
        part for part in (repo_root, env.get("PYTHONPATH", "")) if part
    )
    env.update(
        {
            "HERMES_HOME": str(home),
            "HERMES_KANBAN_DB": str(kb.kanban_db_path()),
            "HERMES_KANBAN_BOARD": "default",
            "HERMES_KANBAN_TASK_ID": task_id,
            "HERMES_KANBAN_TASK": task_id,
            "HERMES_KANBAN_RUN_ID": str(run_id),
            "HERMES_KANBAN_WORKER_COMMAND": json.dumps(argv),
            "HERMES_KANBAN_WORKER_COMPLETION_MODE": completion_mode,
        }
    )
    return subprocess.Popen(
        SUPERVISOR,
        cwd=str(Path(__file__).parents[2]),
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )


def test_supervisor_maps_exit_code_to_canonical_transition(kanban_home):
    with kb.connect() as conn:
        task_id = kb.create_task(conn, title="ok", assignee="engine")
        run_id = _claim_with_run(conn, task_id)

    proc = _run_supervisor(kanban_home, task_id, run_id, [sys.executable, "-c", "pass"])
    assert proc.returncode == 0, proc.stderr
    with kb.connect() as conn:
        assert kb.get_task(conn, task_id).status == "done"


def test_self_reported_success_preserves_worker_metadata(kanban_home):
    with kb.connect() as conn:
        task_id = kb.create_task(conn, title="reported", assignee="engine")
        run_id = _claim_with_run(conn, task_id)
    child = (
        "import os, sys\n"
        f"sys.path.insert(0, {str(Path(__file__).parents[2])!r})\n"
        "from hermes_cli import kanban_db as kb\n"
        "with kb.connect() as conn:\n"
        "    kb.complete_task(conn, os.environ['HERMES_KANBAN_TASK_ID'], "
        "summary='worker summary', metadata={'source': 'helper'}, "
        "expected_run_id=int(os.environ['HERMES_KANBAN_RUN_ID']))\n"
    )

    proc = _run_supervisor_mode(
        kanban_home, task_id, run_id, [sys.executable, "-c", child], "self_reported"
    )
    assert proc.returncode == 0, proc.stderr
    with kb.connect() as conn:
        task = kb.get_task(conn, task_id)
        run = kb.get_run(conn, run_id)
        assert task.status == "done", (proc.stderr, run.summary)
        assert run.outcome == "completed"
        assert run.summary == "worker summary"
        assert run.metadata == {"source": "helper"}


def test_self_reported_exit_zero_after_helper_failure_blocks_protocol_violation(
    kanban_home,
):
    with kb.connect() as conn:
        task_id = kb.create_task(conn, title="helper failure", assignee="engine")
        run_id = _claim_with_run(conn, task_id)
    child = (
        "import subprocess, sys; "
        "subprocess.run([sys.executable, '-c', 'sys.exit(7)']); sys.exit(0)"
    )

    proc = _run_supervisor_mode(
        kanban_home, task_id, run_id, [sys.executable, "-c", child], "self_reported"
    )
    assert proc.returncode == 0, proc.stderr
    with kb.connect() as conn:
        task = kb.get_task(conn, task_id)
        run = kb.get_run(conn, run_id)
        assert task.status == "blocked"
        assert run.outcome == "blocked"
        assert run.summary == "worker_protocol_transition_required"


def test_self_reported_dependency_transition_is_preserved(kanban_home):
    with kb.connect() as conn:
        task_id = kb.create_task(conn, title="dependency", assignee="engine")
        run_id = _claim_with_run(conn, task_id)
        parent_id = kb.create_task(conn, title="Unfinished prerequisite", assignee="owner")
        kb.link_tasks(conn, parent_id, task_id, expected_child_run_id=run_id)
    child = (
        "import os, sys\n"
        f"sys.path.insert(0, {str(Path(__file__).parents[2])!r})\n"
        "from hermes_cli import kanban_db as kb\n"
        "with kb.connect() as conn:\n"
        "    kb.block_task(conn, os.environ['HERMES_KANBAN_TASK_ID'], "
        "reason='waiting for parent', kind='dependency', "
        "expected_run_id=int(os.environ['HERMES_KANBAN_RUN_ID']))\n"
    )

    proc = _run_supervisor_mode(
        kanban_home, task_id, run_id, [sys.executable, "-c", child], "self_reported"
    )
    assert proc.returncode == 0, proc.stderr
    with kb.connect() as conn:
        task = kb.get_task(conn, task_id)
        run = kb.get_run(conn, run_id)
        assert task.status == "todo", (proc.stderr, run.summary)
        assert run.outcome == "blocked"
        assert run.summary == "waiting for parent"


def test_stale_self_reported_supervisor_cannot_touch_later_run(kanban_home):
    with kb.connect() as conn:
        task_id = kb.create_task(conn, title="stale", assignee="engine")
        first_run_id = _claim_with_run(conn, task_id)

    child = "import time; time.sleep(1)"
    proc = _start_supervisor(
        kanban_home,
        task_id,
        first_run_id,
        [sys.executable, "-c", child],
        completion_mode="self_reported",
    )
    with kb.connect() as conn:
        assert kb.block_task(
            conn, task_id, reason="replace first run", expected_run_id=first_run_id
        )
        assert kb.unblock_task(conn, task_id)
        second_run_id = _claim_with_run(conn, task_id)
        assert second_run_id != first_run_id

    assert proc.wait(timeout=30) == 0
    with kb.connect() as conn:
        assert kb.get_task(conn, task_id).current_run_id == second_run_id


def test_stale_supervisor_cannot_overwrite_a_later_run(kanban_home):
    with kb.connect() as conn:
        task_id = kb.create_task(conn, title="fail", assignee="engine")
        first_run_id = _claim_with_run(conn, task_id)

    proc = _start_supervisor(
        kanban_home,
        task_id,
        first_run_id,
        [sys.executable, "-c", "import sys, time; time.sleep(1); sys.exit(3)"],
    )
    with kb.connect() as conn:
        assert kb.block_task(
            conn,
            task_id,
            reason="replace first run",
            expected_run_id=first_run_id,
        )
        assert kb.unblock_task(conn, task_id)
        second_run_id = _claim_with_run(conn, task_id)
        assert second_run_id != first_run_id

    try:
        stdout, stderr = proc.communicate(timeout=30)
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.communicate()
    assert proc.returncode == 0, stderr
    assert not stdout
    with kb.connect() as conn:
        task = kb.get_task(conn, task_id)
        assert task.status == "running"
        assert task.current_run_id == second_run_id


def test_missing_command_reports_no_canonical_outcome(kanban_home, tmp_path):
    with kb.connect() as conn:
        task_id = kb.create_task(conn, title="missing", assignee="engine")
        run_id = _claim_with_run(conn, task_id)

    proc = _run_supervisor(
        kanban_home,
        task_id,
        run_id,
        [str(tmp_path / "does-not-exist")],
    )
    assert proc.returncode != 0
    with kb.connect() as conn:
        assert kb.get_task(conn, task_id).status == "running"


@pytest.mark.live_system_guard_bypass
@pytest.mark.skipif(sys.platform == "win32", reason="POSIX signal witness")
def test_dispatcher_timeout_owns_timeout_state_and_supervisor_only_cleans_up(
    kanban_home, tmp_path,
):
    grandchild_pid_path = tmp_path / "grandchild.pid"
    stubborn = (
        "import pathlib, signal, subprocess, sys, time; "
        f"p=subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(30)']); "
        f"pathlib.Path({str(grandchild_pid_path)!r}).write_text(str(p.pid)); "
        "signal.signal(signal.SIGTERM, signal.SIG_IGN); time.sleep(30)"
    )
    with kb.connect() as conn:
        task_id = kb.create_task(conn, title="timeout", assignee="engine")
        run_id = _claim_with_run(conn, task_id)
        old = int(time.time()) - 10
        conn.execute(
            "UPDATE tasks SET worker_pid = ?, max_runtime_seconds = 1, "
            "started_at = ? WHERE id = ?",
            (0, old, task_id),
        )
        conn.execute(
            "UPDATE task_runs SET started_at = ? WHERE id = ?", (old, run_id)
        )
        conn.commit()

        env = os.environ.copy()
        repo_root = str(Path(__file__).parents[2])
        env["PYTHONPATH"] = os.pathsep.join(
            part for part in (repo_root, env.get("PYTHONPATH", "")) if part
        )
        env.update(
            {
                "HERMES_HOME": str(kanban_home),
                "HERMES_KANBAN_DB": str(kb.kanban_db_path()),
                "HERMES_KANBAN_BOARD": "default",
                "HERMES_KANBAN_TASK_ID": task_id,
                "HERMES_KANBAN_TASK": task_id,
                "HERMES_KANBAN_RUN_ID": str(run_id),
                "HERMES_KANBAN_COMMAND_TERM_GRACE": "0.2",
                "HERMES_KANBAN_WORKER_COMMAND": json.dumps(
                    [sys.executable, "-c", stubborn]
                ),
            }
        )
        proc = subprocess.Popen(
            SUPERVISOR,
            cwd=str(Path(__file__).parents[2]),
            env=env,
        )
        conn.execute(
            "UPDATE tasks SET worker_pid = ? WHERE id = ?", (proc.pid, task_id)
        )
        conn.commit()
        deadline = time.time() + 5
        while time.time() < deadline and not grandchild_pid_path.exists():
            time.sleep(0.05)
        assert grandchild_pid_path.exists()
        timed_out = kb.enforce_max_runtime(conn)
        assert timed_out == [task_id]

    assert proc.wait(timeout=10) != 0
    grandchild_pid = int(grandchild_pid_path.read_text(encoding="utf-8"))
    deadline = time.time() + 5
    while time.time() < deadline and kb._pid_alive(grandchild_pid):
        time.sleep(0.05)
    assert not kb._pid_alive(grandchild_pid)
    with kb.connect() as conn:
        task = kb.get_task(conn, task_id)
        assert task.status == "ready"
        assert task.consecutive_failures == 1
        kinds = [
            row["kind"]
            for row in conn.execute(
                "SELECT kind FROM task_events WHERE task_id = ?", (task_id,)
            )
        ]
        assert "timed_out" in kinds
        assert "blocked" not in kinds


def test_windows_supervisor_termination_uses_tree_kill(monkeypatch):
    from hermes_cli import _subprocess_compat as compat
    from hermes_cli import kanban_command_worker as worker

    child = object()
    killed = []
    monkeypatch.setattr(compat, "IS_WINDOWS", True)
    monkeypatch.setattr(compat, "kill_process_tree", lambda proc: killed.append(proc))

    worker._terminate_child_tree(child)

    assert killed == [child]


def test_windows_dispatcher_termination_uses_tree_kill(monkeypatch):
    from hermes_cli import _subprocess_compat as compat

    calls = []

    def fake_run(argv, **kwargs):
        calls.append((argv, kwargs))
        return subprocess.CompletedProcess(argv, 0)

    monkeypatch.setattr(compat, "IS_WINDOWS", True)
    monkeypatch.setattr(compat.subprocess, "run", fake_run)
    compat.terminate_process_tree(1234, force=True)

    assert calls
    assert calls[0][0] == ["taskkill", "/T", "/F", "/PID", "1234"]


@pytest.mark.platforms("posix")
def test_posix_termination_falls_back_when_killpg_is_unavailable(monkeypatch):
    from hermes_cli import _subprocess_compat as compat

    sent = []
    monkeypatch.setattr(compat.os, "getpgid", lambda pid: pid)
    monkeypatch.delattr(compat.os, "killpg", raising=False)
    monkeypatch.setattr(compat.os, "kill", lambda pid, signum: sent.append((pid, signum)))

    compat.terminate_process_tree(1234, force=True)

    assert sent == [(1234, getattr(signal, "SIGKILL", signal.SIGTERM))]
