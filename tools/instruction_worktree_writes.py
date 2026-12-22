"""Instruction-file writes inside a git working copy that is not a live instruction source.

Operator decision 2026-11-23 (standing): an agent may change instruction files (AGENTS.md, SOUL.md,
CLAUDE.md, ...) in a repo working copy to make a PR, without approval per write. The change still goes
through PR, CI, review and the repo's own rollout. The account's own instruction files and the main checkouts
that agents read their instructions from stay behind the approval gate in ``file_tools_write_guards``.

On this release that gate does NOT ask for an instruction file that lives inside the active Hermes home or
anywhere under the Hermes root: the agent's own SOUL.md, the root's and that of every profile under it are
written without approval. That is an older, separate gap in the gate, which this module neither opens nor closes.

``pr_worktree_write_allowed`` answers one question for ONE path: may the gate skip its approval prompt?
It says yes only when ALL of these hold, judged on the path as written and on its realpath alike:

* the terminal backend is the local host (a container or ssh path is not a host path);
* the path lies in a LINKED GIT WORKTREE whose registration agrees both ways: the worktree's ``.git`` file
  names ``<main>/.git/worktrees/<id>`` and that directory names the worktree's ``.git`` file back. A bare
  ``.git`` directory (a clone or ``git init``) is no proof and keeps asking: the file tools cannot forge a
  registration because a write to a ``.git`` entry or to ``.git/worktrees/**`` always asks
  (``registration_write_reason``);
* that worktree lies inside a scratch root: ``~/tmp``, ``~/<name>-wt`` or the Hermes runner's kanban workspaces;
* the path is not under a protected location (below) and no worktree root above it is a main checkout;
* the file is not the real target of a live instruction (a symlink from a live directory into the worktree);
* an existing target is not hardlinked.

Protected locations: system trees, the account's tool homes, every Hermes profile (nested ones too) WITH the
target of a profile symlink, the active Hermes home and the workspaces named in the live-source list.

Live directories, whose instruction files are followed to their real target: every account home and each of
its direct subdirectories except ``~/tmp`` (``~/.claude``, ``~/.codex``, main checkouts), every profile, the
Hermes homes, the listed workspaces, and the ``.claude`` directory of each. Only the directory itself is
listed, never its tree: a symlink deeper inside a checkout or profile is not seen.

The real path of a live directory and of its ``.claude`` is live too, whether it exists or not: an instruction
file written directly into it asks, so a linked working copy cannot gain one unasked. A link in a home counts
while its target is still missing. The home, ``.claude``, ``.codex`` and ``.hermes`` of every account under
``/home``, and ``/etc/claude-code``, are never listed: the usual spellings of the protected names are looked up
in them, as in a home subdirectory that cannot be listed. Accepted limits: what this account may not see stays
unseen (another account's ``.codex`` and ``.hermes``), other directories of other accounts are not looked at,
and operator patterns are not looked up by name.

Anything else, an unreadable live-source list included, answers no and the gate asks as before. Nothing
here reads the environment: ``HOME`` or a flag cannot move a boundary, only files owned by root can.

The answer alone does not make a write safe: between the check and the write the file or a directory above it
can be swapped for a symlink to a live file. So an allowed path is also GRANTED for the rest of the tool call
(``grant_scope``), and the file operations write a granted path with ``pinned_write`` / ``pinned_delete`` /
``pinned_move``: every directory is opened without following a symlink and the temp file, rename or unlink
happens relative to that open directory. A swap can then never redirect the write: the worst it does is make
the write fail, or land in the directory that was checked. The write replaces the directory entry and never
opens the old file, so a hardlink swapped in cannot be written through either.

What no check inside this process can prevent: a process of the same account that renames a directory above
the target (or edits ``.git``/the registration) in the microseconds between the readlink of the open directory
and the rename. The guarantee holds against the file tools and against a symlink or hardlink swap, not against
a shell that actively rebuilds the worktree around the write. Linux only: elsewhere the allowance stays off.
"""

import contextlib
import errno
import fnmatch
import json
import os
import secrets
import stat
import sys
import threading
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
# Fixed places looked up by name, never listed: in every account under the first, and the system's own.
_ACCOUNT_HOMES = "/home"
_ACCOUNT_PLACES = ("", ".claude", ".codex", ".hermes")
_SYSTEM_INSTRUCTION_DIR = "/etc/claude-code"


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


def _profile_trees(homes: set[str]) -> list[str]:
    """Realpath of every Hermes profile, nested ones (``profiles/a/profiles/b``) and symlink targets included:
    the target of a profile symlink (a scratch directory) is as live as ``~/.hermes/profiles/<name>`` itself.
    A profile list that exists but cannot be read raises: the caller then asks."""
    pending = [os.path.join(home, ".hermes") for home in homes] + _hermes_trees()
    trees: set[str] = set()
    while pending:
        profiles = os.path.join(pending.pop(), "profiles")
        try:
            names = os.listdir(profiles)
        except (FileNotFoundError, NotADirectoryError):
            continue
        for name in names:
            tree = os.path.realpath(os.path.join(profiles, name))
            if tree not in trees:
                trees.add(tree)
                pending.append(tree)
    return list(trees)


def _named_targets(place: str) -> set[str]:
    """Where links under the usual spellings of the protected names in ``place`` lead, without listing it; a
    plain file there is covered by the directory itself. No access is no error."""
    from tools.file_tools_write_guards import _PROTECTED_INSTRUCTION_BASENAMES

    names = set()
    for name in _PROTECTED_INSTRUCTION_BASENAMES:
        stem, extension = os.path.splitext(name)
        names.update({name, stem.upper() + extension, stem.title() + extension})
    paths = (os.path.join(place, name) for name in names)
    return {os.path.realpath(path) for path in paths if os.path.islink(path)}


def _instruction_targets(workspaces: list[str], homes: set[str]) -> set[str]:
    """Realpath of every instruction file that sits in a live directory (where a live symlink really leads), and
    of every live directory and its ``.claude``, existing or not: a file created directly there is live at once.

    Lists those directories only, no trees, so a write stays quick. An unreadable live directory raises (the
    caller then asks); a subdirectory of a home that cannot be listed is looked up by name."""
    from tools.file_tools_write_guards import _PROTECTED_INSTRUCTION_BASENAMES, _protected_instruction_config

    patterns = [pattern.lower() for pattern in _protected_instruction_config()[1]]
    targets: set[str] = set()

    def collect(directory: str, *, by_name_if_unlistable: bool = False) -> None:
        real = os.path.realpath(directory)
        dot = os.path.join(real, ".claude")
        targets.update((real, os.path.realpath(dot) if os.path.islink(dot) else dot))
        for place in (directory, os.path.join(directory, ".claude")):
            try:
                with os.scandir(place) as entries:
                    for entry in entries:
                        name = entry.name.casefold()
                        if (name in _PROTECTED_INSTRUCTION_BASENAMES
                                or any(fnmatch.fnmatch(entry.name.lower(), p) for p in patterns)):
                            targets.add(os.path.realpath(entry.path))
            except (FileNotFoundError, NotADirectoryError):
                pass
            except PermissionError:
                if not by_name_if_unlistable:
                    raise
                targets.update(_named_targets(place))

    hermes = [os.path.join(home, ".hermes") for home in homes] + _hermes_trees()
    for directory in {*homes, *workspaces, *hermes, *_profile_trees(homes)}:
        collect(directory)
    for home in homes:
        with os.scandir(home) as entries:
            subdirectories = [
                e.path for e in entries if e.name != _ACCOUNT_SCRATCH
                # a link with a missing target becomes a live directory the moment the target appears
                and (os.path.isdir(e.path) or (e.is_symlink() and not os.path.lexists(os.path.realpath(e.path))))]
        for directory in subdirectories:
            collect(directory, by_name_if_unlistable=True)
    places = [os.path.join(_ACCOUNT_HOMES, account, place)
              for account in os.listdir(_ACCOUNT_HOMES) for place in _ACCOUNT_PLACES]
    for place in [*places, _SYSTEM_INSTRUCTION_DIR]:
        targets.add(os.path.realpath(place))
        targets.update(_named_targets(place))
    return targets


def _protected_location(path: str, workspaces: list[str], homes: set[str]) -> bool:
    for tree in _SYSTEM_TREES:
        if _within(path, tree):
            return True
    if any(_within(path, workspace) for workspace in workspaces):
        return True
    for tree in _hermes_trees():
        if _within(path, tree) and not _in_runner_workspace(path, tree):
            return True
    if any(_within(path, tree) for tree in _profile_trees(homes)):
        return True
    for home in homes:
        if os.path.dirname(path) == home:  # CLAUDE.md, AGENTS.md, SOUL.md ... of the account itself
            return True
        for name in _HOME_PROTECTED_DIRS:
            for tree in {os.path.join(home, name), os.path.realpath(os.path.join(home, name))}:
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


def _first_line(path: str) -> str:
    with open(path, encoding="utf-8-sig", errors="replace") as handle:
        return handle.readline(4096).strip()


def _is_linked_worktree(directory: str) -> bool:
    """``directory`` is the root of a linked git worktree whose registration agrees both ways.

    Forth: its ``.git`` is a plain file ``gitdir: <main>/.git/worktrees/<id>`` and that admin directory is a
    real directory of a real repository (``<main>/.git`` with ``HEAD`` and ``objects``), whose ``commondir``
    leads back to ``<main>/.git``. Back: the admin directory's ``gitdir`` file names ``<directory>/.git``. Every
    path is compared as written, symlinks are refused, so a lookalike cannot borrow a registration. A
    ``.git`` directory (clone, ``git init``) is no worktree: nothing the file tools can write is evidence."""
    marker = os.path.join(directory, ".git")
    try:
        if directory != os.path.realpath(directory) or not stat.S_ISREG(os.lstat(marker).st_mode):
            return False
        first = _first_line(marker)
        if not first.startswith("gitdir:"):
            return False
        admin = os.path.normpath(os.path.join(directory, first[len("gitdir:"):].strip()))
        common = os.path.dirname(os.path.dirname(admin))
        if (admin != os.path.realpath(admin) or os.path.basename(os.path.dirname(admin)) != "worktrees"
                or os.path.basename(common) != ".git" or common != os.path.realpath(common)):
            return False
        if not (os.path.isfile(os.path.join(common, "HEAD")) and os.path.isdir(os.path.join(common, "objects"))
                and os.path.isfile(os.path.join(admin, "HEAD"))):
            return False
        if os.path.normpath(os.path.join(admin, _first_line(os.path.join(admin, "commondir")))) != common:
            return False
        return os.path.normpath(_first_line(os.path.join(admin, "gitdir"))) == marker
    except OSError:
        return False


def registration_write_reason(filepath: str, task_id: str = "default") -> str | None:
    """A label when ``filepath`` is a ``.git`` entry or lies in ``.git/worktrees``, else ``None``.

    The proof that a directory is a linked worktree is its registration; a write to it by the file tools would
    forge that proof, so such a write ALWAYS asks, however the path is spelled (as written, resolved, or as a
    directory entry) and whichever operation (write, patch, V4A Add/Update/Delete/Move endpoint) names it.
    A local path that cannot be resolved asks as well. Non-local backends have nothing to protect here: ``None``."""
    from tools.file_tools_paths import (
        _expand_tilde, _resolve_base_dir, _resolve_entry_for_task, _resolve_path_for_task, _terminal_env_type_for_task)

    try:
        if _terminal_env_type_for_task(task_id) != "local":
            return None  # a container, ssh or hosted path is no host path: the allowance never applies there
        from tools.environments.sandbox_scope import hosted_scope

        if hosted_scope() is not None:
            return None
    except ImportError:  # releases without hosted sandboxes
        pass
    try:
        spellings = {
            os.path.normpath(os.path.join(str(_resolve_base_dir(task_id)), _expand_tilde(filepath))),
            str(_resolve_path_for_task(filepath, task_id)),
            str(_resolve_entry_for_task(filepath, task_id))}
    except Exception:  # health: allow BLE001 -- security boundary: whatever cannot be judged keeps asking
        return ".git (worktree registration)"
    for spelling in spellings:
        parts = [part.casefold() for part in os.path.normpath(spelling).split(os.sep)]
        for index, part in enumerate(parts):
            if part == ".git" and (index == len(parts) - 1 or parts[index + 1] == "worktrees"):
                return ".git (worktree registration)"
    return None


def _git_roots_above(path: str) -> list[str]:
    roots = []
    current = os.path.dirname(path)
    while True:
        if _is_linked_worktree(current):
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
    targets = _instruction_targets(workspaces, homes)
    return path not in targets and os.path.dirname(path) not in targets


def _not_hardlinked(real: str) -> bool:
    try:
        return not os.path.exists(real) or os.stat(real).st_nlink <= 1
    except OSError:
        return False


# ── grants: what the gate allowed in this tool call, and what the file operations then write pinned ──

_state = threading.local()


@contextlib.contextmanager
def grant_scope():
    """Around one write_file / patch call: the paths the gate lets through are granted inside it only."""
    previous = getattr(_state, "grants", None)
    _state.grants = {}
    try:
        yield
    finally:
        _state.grants = previous


def _grants() -> dict | None:
    return getattr(_state, "grants", None)


def granted_path(filepath: str, entry: bool = False) -> str | None:
    """The path the gate checked for ``filepath`` (``entry``: the directory entry itself, for delete and move),
    or ``None`` when the gate granted nothing for it. The file tools write THIS path, never a fresh resolution
    of ``filepath``: a swap after the check then cannot change where the write lands."""
    grants = _grants()
    found = grants.get(filepath) if grants else None
    return found[1 if entry else 0] if found else None


def is_granted(path: str) -> bool:
    """``path`` (as handed to a file operation) is one the gate granted in this tool call."""
    grants = _grants()
    return bool(grants) and any(os.path.normpath(path) in keys for keys in grants.values())


def _allowed(filepath: str, task_id: str) -> bool:
    from tools.file_tools_paths import (
        _expand_tilde, _resolve_base_dir, _resolve_entry_for_task, _resolve_path_for_task,
        _terminal_env_type_for_task)

    if sys.platform != "linux":
        return False  # the pinned write needs /proc/self/fd and openat semantics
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
    if not (all(_acceptable_location(spelling, workspaces) for spelling in {written, real})
            and _not_hardlinked(real)):
        return False
    grants = _grants()
    if grants is not None:
        entry = os.path.normpath(str(_resolve_entry_for_task(filepath, task_id)))
        grants[filepath] = (real, entry)
    return True


def pr_worktree_write_allowed(filepath: str, task_id: str = "default") -> bool:
    """True when the approval gate may let a write to this instruction file pass without asking."""
    try:
        return _allowed(filepath, task_id)
    except Exception:  # health: allow BLE001 -- security boundary: whatever cannot be judged keeps asking
        return False


# ── the pinned write ─────────────────────────────────────────────────────────────────────────────

_DIR_FLAGS = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0)


class _Refused(Exception):
    """The pinned operation found the path no longer what the gate checked: nothing was written."""


@contextlib.contextmanager
def _pinned_parent(path: str, *, create: bool):
    """Yield ``(dir_fd, name)``: ``path``'s directory opened component by component without following a symlink.

    Once open, the directory is judged by where it really lives (``/proc/self/fd``): it must be the spelled
    directory, and a PR working copy that is no live source. Missing directories are created only after that,
    relative to the open directory, so a swap cannot redirect them either."""
    parts = path.split(os.sep)[1:]
    if not os.path.isabs(path) or os.path.normpath(path) != path or not parts or parts[-1] in ("", ".", ".."):
        raise _Refused("the path is not an absolute, normalised file path")
    workspaces = _live_workspaces()
    if workspaces is None:
        raise _Refused("the list of live instruction sources cannot be read")
    fds: list[int] = []
    try:
        fds.append(os.open(os.sep, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_CLOEXEC", 0)))
        missing: list[str] = []
        for index, part in enumerate(parts[:-1]):
            try:
                fds.append(os.open(part, _DIR_FLAGS, dir_fd=fds[-1]))
            except FileNotFoundError:
                missing = parts[index:-1]
                break
            except OSError as exc:  # ELOOP: a symlink; ENOTDIR: a file in the way
                raise _Refused(f"{part!r} is not a plain directory ({exc.strerror})") from exc
        opened = parts[:len(parts) - 1 - len(missing)]
        if os.readlink(f"/proc/self/fd/{fds[-1]}") != os.sep + os.sep.join(opened):
            raise _Refused("a directory of the path was moved")
        if not _acceptable_location(path, workspaces):
            raise _Refused("the path is not in a PR working copy, or is a live instruction source")
        if not _not_hardlinked_entry(fds[-1], parts[-1]):
            raise _Refused("the file is hardlinked")
        if missing and not create:
            raise FileNotFoundError(errno.ENOENT, "its directory does not exist", path)
        for part in missing:
            os.mkdir(part, 0o777, dir_fd=fds[-1])
            fds.append(os.open(part, _DIR_FLAGS, dir_fd=fds[-1]))
        yield fds[-1], parts[-1]
    finally:
        for fd in fds:
            with contextlib.suppress(OSError):
                os.close(fd)


def _not_hardlinked_entry(dir_fd: int, name: str) -> bool:
    """Same rule as ``_not_hardlinked``, on the entry itself (a symlink is judged by the link, not its target)."""
    try:
        return os.stat(name, dir_fd=dir_fd, follow_symlinks=False).st_nlink <= 1
    except FileNotFoundError:
        return True


def _refusal(path: str, why: object) -> str:
    return (f"Refused to change {path}: {why}. The path changed after the approval check, so nothing was written "
            "or removed; check it and try again.")


def pinned_write(path: str, data: bytes) -> str | None:
    """Replace ``path`` with ``data`` inside the directory that was checked; ``None`` on success, else an error.

    The temp file is created in that open directory and renamed over the NAME: whatever the name holds now
    (a symlink, a hardlink) is replaced, never opened, so only this working copy's entry changes."""
    try:
        with _pinned_parent(path, create=True) as (dir_fd, name):
            try:
                existing = os.stat(name, dir_fd=dir_fd, follow_symlinks=False)
                mode = stat.S_IMODE(existing.st_mode) if stat.S_ISREG(existing.st_mode) else None
            except FileNotFoundError:
                mode = None
            tmp = f".hermes-tmp.{secrets.token_hex(6)}"
            fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | getattr(os, "O_CLOEXEC", 0),
                         0o666 if mode is None else 0o600, dir_fd=dir_fd)
            try:
                if mode is not None:
                    with contextlib.suppress(OSError):
                        os.fchmod(fd, mode)  # before any content, as the unpinned write does
                with open(fd, "wb") as handle:
                    handle.write(data)
                os.rename(tmp, name, src_dir_fd=dir_fd, dst_dir_fd=dir_fd)
            except BaseException:
                with contextlib.suppress(OSError):
                    os.unlink(tmp, dir_fd=dir_fd)
                raise
    except _Refused as exc:
        return _refusal(path, exc)
    except OSError as exc:
        return f"{exc.strerror or exc}: {exc.filename or path}"
    return None


def pinned_delete(path: str) -> str | None:
    """Remove the entry ``path`` (a symlink is removed, not followed) in the checked directory; ``None`` on success."""
    try:
        with _pinned_parent(path, create=False) as (dir_fd, name):
            os.unlink(name, dir_fd=dir_fd)
    except FileNotFoundError:
        return None  # already gone, as the unpinned delete treats it
    except _Refused as exc:
        return _refusal(path, exc)
    except OSError as exc:
        return f"{exc.strerror or exc}: {path}"
    return None


def pinned_move(src: str, dst: str) -> str | None:
    """Rename entry ``src`` to ``dst``, both inside checked directories; ``None`` on success."""
    try:
        with _pinned_parent(src, create=False) as (src_fd, src_name), _pinned_parent(dst, create=False) as (dst_fd, dst_name):
            os.rename(src_name, dst_name, src_dir_fd=src_fd, dst_dir_fd=dst_fd)
    except _Refused as exc:
        return f"Refused to move {src} -> {dst}: {exc}. Nothing was moved."
    except OSError as exc:
        return f"{exc.strerror or exc}: {exc.filename or src}"
    return None
