"""A profile on another release is launched through its own CLI; everyone else keeps the module worker."""

import subprocess
import sys
from pathlib import Path

import pytest

from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_dispatch as dispatch


@pytest.fixture
def spawn(monkeypatch, tmp_path):
    """Run ``_default_spawn`` for a card of profile ``engine`` and capture what would be launched."""
    root = tmp_path / ".hermes"
    (root / "profiles" / "engine").mkdir(parents=True)
    (root / "config.yaml").write_text("{}\n", encoding="utf-8")
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.setenv("HERMES_HOME", str(root))
    captured = {}

    class Proc:
        pid = 4242

    def popen(cmd, *args, **kwargs):
        captured.update(cmd=list(cmd), env=dict(kwargs["env"]))
        return Proc()

    monkeypatch.setattr(subprocess, "Popen", popen)
    monkeypatch.setattr(dispatch, "_retag_legacy_worker_sessions", lambda _root: None)
    monkeypatch.setattr(dispatch, "_restart_safe_worker_argv", lambda task, cmd: cmd)
    monkeypatch.setattr(dispatch, "_resolve_worker_cli_toolsets", lambda home: ["file", "terminal"])
    monkeypatch.setattr("terminal_backends.local._resolve_hermes_bin_dir", lambda: None)

    def run(config="{}\n", **options):
        (root / "profiles" / "engine" / "config.yaml").write_text(config, encoding="utf-8")
        options.setdefault("model_override", "model")  # past the model preflight before any launch
        task = kb.Task(
            id="t_transport", title="card", body=None, assignee="engine", status="running", priority=0,
            created_by="test", created_at=1, started_at=None, completed_at=None, workspace_kind="dir",
            workspace_path=None, claim_lock="lock", claim_expires=None, tenant=None, current_run_id=7,
            **options,
        )
        dispatch._default_spawn(task, str(workspace), board="mixed")
        return captured

    run.root, run.captured = root, captured
    return run


def _pinned(env) -> bool:
    return str(Path(dispatch.__file__).parents[1]) in env.get("PYTHONPATH", "").split(":")


def test_cli_profile_is_launched_by_its_own_launcher(spawn, monkeypatch):
    monkeypatch.setenv("HERMES_BIN", "/trusted/profile-launcher")
    launched = spawn(
        "kanban:\n  worker_transport: cli\n",
        skills=["review"], model_override="model", provider_override="provider", reasoning_effort="high",
    )
    assert launched["cmd"] == [
        "/trusted/profile-launcher", "-p", "engine", "--cli", "--accept-hooks",
        "--skills", "review", "-m", "model", "--provider", "provider",
        "--reasoning", "high", "--toolsets", "file,terminal", "chat", "-q", "work kanban task t_transport",
    ]
    env = launched["env"]
    assert env["HERMES_KANBAN_TASK"] == "t_transport"
    assert env["HERMES_KANBAN_RUN_ID"] == "7"
    assert env["HERMES_KANBAN_CLAIM_LOCK"] == "lock"
    assert env["HERMES_KANBAN_BOARD"] == "mixed"
    assert not _pinned(env)


def test_cli_without_a_launcher_keeps_this_install(spawn, monkeypatch):
    monkeypatch.delenv("HERMES_BIN", raising=False)
    launched = spawn("kanban:\n  worker_transport: cli\n")
    assert launched["cmd"][0] == sys.executable
    assert launched["cmd"][-3:] == ["chat", "-q", "work kanban task t_transport"]
    assert _pinned(launched["env"])


def test_the_dispatcher_setting_does_not_choose_for_the_assignee(spawn):
    (spawn.root / "config.yaml").write_text("kanban:\n  worker_transport: cli\n", encoding="utf-8")
    launched = spawn()
    assert launched["cmd"] == [sys.executable, "-P", "-m", "hermes_cli.kanban_worker_client"]
    assert _pinned(launched["env"])


def test_an_unknown_transport_refuses_before_any_launch(spawn):
    with pytest.raises(ValueError, match="worker_transport"):
        spawn("kanban:\n  worker_transport: clii\n")
    assert not spawn.captured
