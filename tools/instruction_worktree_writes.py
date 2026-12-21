"""Instruction-file writes inside a git working copy that is not a live instruction source.

Operator decision 2026-11-23 (standing): an agent may change instruction files (AGENTS.md, SOUL.md,
CLAUDE.md, ...) in a repo working copy to make a PR, without approval per write. The change still goes
through PR, CI, review and the repo's own rollout. The LIVE instructions stay behind the approval gate in
``file_tools_write_guards``: profile homes, the account's own instruction files, and the main checkouts
that agents read their instructions from.

``pr_worktree_write_allowed`` answers one question for ONE path: may the gate skip its approval prompt?
It says yes only when ALL of these hold, judged on the path as written and on its realpath alike:

* the terminal backend is the local host (a container or ssh path is not a host path);
* the path lies in a git working copy (linked worktree or clone) with a valid ``.git``, inside a scratch
  root: ``~/tmp``, ``~/<name>-wt`` or the Hermes runner's kanban workspaces;
* the path is not under a protected location (below) and no git root above it is a main checkout;
* an existing target is not hardlinked (realpath cannot see a hardlink to a live file).

Anything else, an unreadable live-source list included, answers no and the gate asks as before. Nothing
here reads the environment: ``HOME`` or a flag cannot move a boundary, only files owned by root can.
"""

import json
import os
from pathlib import Path

try:  # POSIX only: the account home comes from the password database, never from $HOME
    import pwd
except ImportError:  # pragma: no cover - Windows: the allowance stays off
    pwd = None

# Root-owned generation that lists the workspace (main checkout) of every agent connection.
# A test may point it elsewhere; production never changes it.
LIVE_SOURCES_FILE = "/var/lib/oos-agent-config/current/agent-connections.json"

# Under every account home: configuration of the agents themselves and of the tools that run them.
_HOME_PROTECTED_DIRS = (".claude", ".codex", ".local", ".config", ".ssh", ".hermes")
# Absolute system trees that never hold a PR working copy.
_SYSTEM_TREES = ("/etc", "/usr", "/opt", "/srv", "/var", "/boot", "/root", "/run", "/proc", "/sys", "/dev")
# Where a PR working copy may live: per account ``~/tmp`` and ``~/<name>-wt``, and the runner's workspaces.
# Any other place in a home (``~/workspaces``, ``~/.codex-profiles``, ...) may hold live instructions.
_ACCOUNT_SCRATCH = "tmp"
_ACCOUNT_SCRATCH_SUFFIX = "-wt"
# Working copies of the Hermes runner itself (kanban tasks) are not live instructions.
_RUNNER_WORKSPACES = ("kanban", "workspaces")


def _within(path: str, tree: str) -> bool:
    return path == tree or path.startswith(tree.rstrip(os.sep) + os.sep)


def _account_home() -> str | None:
    """Home of the account this process runs as, from the password database."""
    if pwd is None or not hasattr(os, "getuid"):
        return None
    try:
        return os.path.realpath(pwd.getpwuid(os.getuid()).pw_dir)  # windows-footgun: ok -- guarded by the hasattr above
    except KeyError:
        return None


def _homes_for(path: str) -> set[str]:
    """Account homes that apply to ``path``: this account's, and ``/home/<user>`` when the path is in one."""
    homes = set()
    own = _account_home()
    if own:
        homes.add(own)
    parts = path.split(os.sep)
    if len(parts) > 2 and parts[1] == "home" and parts[2]:
        homes.add(os.sep.join(parts[:3]))
    return homes


def _live_workspaces() -> list[str] | None:
    """Realpaths of every agent workspace in the live-source list; ``None`` when it cannot be read.

    ``None`` (missing, unreadable, not JSON, no workspace at all) switches the whole allowance off."""
    try:
        data = json.loads(Path(LIVE_SOURCES_FILE).read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        return None
    found: list[str] = []

    def walk(node) -> None:
        if isinstance(node, dict):
            for key, value in node.items():
                if key == "workspace" and isinstance(value, str):
                    found.append(value)
                elif key == "cron_workspaces" and isinstance(value, dict):
                    found.extend(v for v in value.values() if isinstance(v, str))
                else:
                    walk(value)
        elif isinstance(node, list):
            for item in node:
                walk(item)

    walk(data)
    return [os.path.realpath(p) for p in found if os.path.isabs(p)] or None


def _hermes_trees() -> list[str]:
    """The active Hermes home and, for a named profile, the Hermes root above it."""
    from hermes_constants import get_hermes_home

    home = os.path.realpath(str(get_hermes_home()))  # an unresolvable home raises: the caller then asks
    parent = os.path.dirname(home)
    if os.path.basename(parent) == "profiles":
        return [home, os.path.dirname(parent)]
    return [home]


def _in_runner_workspace(path: str, hermes_tree: str) -> bool:
    """True for ``<tree>/kanban/workspaces/**``."""
    if not _within(path, hermes_tree):
        return False
    parts = os.path.relpath(path, hermes_tree).split(os.sep)
    return parts[:2] == list(_RUNNER_WORKSPACES) and len(parts) > 2


def _protected_location(path: str, workspaces: list[str], homes: set[str]) -> bool:
    for tree in _SYSTEM_TREES:
        if _within(path, tree):
            return True
    if any(_within(path, workspace) for workspace in workspaces):
        return True
    for tree in _hermes_trees():
        if _within(path, tree) and not _in_runner_workspace(path, tree):
            return True
    for home in homes:
        if os.path.dirname(path) == home:  # CLAUDE.md, AGENTS.md, SOUL.md ... of the account itself
            return True
        for name in _HOME_PROTECTED_DIRS:
            tree = os.path.join(home, name)
            if _within(path, tree) and not (name == ".hermes" and _in_runner_workspace(path, tree)):
                return True
    return False


def _in_scratch(path: str, homes: set[str]) -> bool:
    for home in homes:
        if not _within(path, home) or path == home:
            continue
        top = os.path.relpath(path, home).split(os.sep)[0]
        if top == _ACCOUNT_SCRATCH or (top.endswith(_ACCOUNT_SCRATCH_SUFFIX) and len(top) > len(_ACCOUNT_SCRATCH_SUFFIX)):
            return True
        if _in_runner_workspace(path, os.path.join(home, ".hermes")):
            return True
    return any(_in_runner_workspace(path, tree) for tree in _hermes_trees())


def _is_git_root(directory: str) -> bool:
    """``directory`` holds a structurally valid ``.git``: a repository, or a linked worktree that points back."""
    marker = os.path.join(directory, ".git")
    try:
        if os.path.islink(marker):
            return False
        if os.path.isdir(marker):
            return os.path.isfile(os.path.join(marker, "HEAD")) and os.path.isdir(os.path.join(marker, "objects"))
        if not os.path.isfile(marker):
            return False
        with open(marker, encoding="utf-8-sig", errors="replace") as handle:
            first = handle.readline(4096).strip()
        if not first.startswith("gitdir:"):
            return False
        gitdir = os.path.realpath(os.path.join(directory, first[len("gitdir:"):].strip()))
        if not (os.path.isfile(os.path.join(gitdir, "HEAD")) and os.path.isfile(os.path.join(gitdir, "commondir"))):
            return False
        with open(os.path.join(gitdir, "gitdir"), encoding="utf-8-sig", errors="replace") as handle:
            back = handle.readline(4096).strip()
        return os.path.realpath(back) == os.path.realpath(marker)
    except OSError:
        return False


def _git_roots_above(path: str) -> list[str]:
    roots = []
    current = os.path.dirname(path)
    while True:
        if _is_git_root(current):
            roots.append(current)
        parent = os.path.dirname(current)
        if parent == current:
            return roots
        current = parent


def _acceptable_location(path: str, workspaces: list[str]) -> bool:
    """``path`` (one spelling of the target) lies in a PR working copy and in no live source."""
    if os.path.basename(os.path.dirname(path)).lower() == ".hermes":
        return False  # <repo>/.hermes/config.yaml steers behaviour: keeps asking
    homes = _homes_for(path)
    if _protected_location(path, workspaces, homes) or not _in_scratch(path, homes):
        return False
    roots = _git_roots_above(path)
    if not roots:
        return False
    for root in roots:
        if os.sep + ".git" + os.sep in path[len(root):] + os.sep:
            return False  # inside the repository's own metadata
        if any(_within(home, root) for home in homes):
            return False  # a repository over a whole home would turn everything in it into a working copy
        if os.path.dirname(root) in homes:
            return False  # ~/<repo>: where the agents' main checkouts live, listed or not
        if root in workspaces:
            return False
    return True


def _not_hardlinked(real: str) -> bool:
    try:
        return not os.path.exists(real) or os.stat(real).st_nlink <= 1
    except OSError:
        return False


def _allowed(filepath: str, task_id: str) -> bool:
    from tools.file_tools_paths import (
        _expand_tilde, _resolve_base_dir, _resolve_path_for_task, _terminal_env_type_for_task)

    if _terminal_env_type_for_task(task_id) != "local":
        return False
    try:
        from tools.environments.sandbox_scope import hosted_scope

        if hosted_scope() is not None:
            return False
    except ImportError:  # releases without hosted sandboxes
        pass
    workspaces = _live_workspaces()
    if workspaces is None:
        return False
    # Both spellings must pass: the path as written (a live name that merely points into a working copy
    # fails here) and where it really lands (a working-copy name that points at a live file fails there).
    written = os.path.normpath(os.path.join(str(_resolve_base_dir(task_id)), _expand_tilde(filepath)))
    real = os.path.realpath(str(_resolve_path_for_task(filepath, task_id)))
    return (_acceptable_location(written, workspaces) and _acceptable_location(real, workspaces)
            and _not_hardlinked(real))


def pr_worktree_write_allowed(filepath: str, task_id: str = "default") -> bool:
    """True when the approval gate may let a write to this instruction file pass without asking."""
    try:
        return _allowed(filepath, task_id)
    except Exception:  # health: allow BLE001 -- security boundary: whatever cannot be judged keeps asking
        return False
