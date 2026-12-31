"""Opt-in CLI launch route for a Kanban worker whose profile runs another release.

Temporary, for a fleet in which profiles run different releases: ``kanban.worker_transport: cli`` in the
ASSIGNEE's config launches the card as ``hermes ... chat -q``, so that profile's own launcher picks the
release that runs it. Only for a release whose own CLI runs the turn: in a release where the gateway runs
CLI turns (this one) the card context never reaches the turn, so such a profile keeps the default.
Remove once every participant runs a release that takes the module worker.
"""

from __future__ import annotations

import contextlib
from typing import Optional


def cli_worker_argv(task, profile_arg: str, hermes_home: Optional[str]) -> Optional[list[str]]:
    """The CLI command for this card, or None for the default module worker.

    Chosen from config before the launch, never as a fallback after an owner error: an owner may have
    admitted the card before the transport failed, and a second launch could run it twice.
    """
    from hermes_cli import kanban_db_dispatch as dispatch
    from hermes_cli.config import load_config

    with (dispatch._worker_profile_scope(hermes_home) if hermes_home else contextlib.nullcontext()):
        transport = load_config().get("kanban", {}).get("worker_transport", "gateway")
    if transport == "gateway":
        return None
    if transport != "cli":
        raise ValueError("kanban.worker_transport must be 'gateway' or 'cli'")
    argv = [*dispatch._resolve_hermes_argv(), "-p", profile_arg, "--cli", "--accept-hooks"]
    for skill in task.skills or ():
        if skill:
            argv += ["--skills", skill]
    if task.model_override:
        argv += ["-m", task.model_override]
        if task.provider_override:
            argv += ["--provider", task.provider_override]
    if task.reasoning_effort:
        argv += ["--reasoning", task.reasoning_effort]
    toolsets = dispatch._resolve_worker_cli_toolsets(hermes_home)
    if toolsets:
        argv += ["--toolsets", ",".join(toolsets)]
    return [*argv, "chat", "-q", f"work kanban task {task.id}"]
