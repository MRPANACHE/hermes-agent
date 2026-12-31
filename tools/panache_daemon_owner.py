"""A browser-harness daemon is stopped by its maker when a session or a process ends.

Processes of one profile share the daemon of a ``BU_NAME``. The maker's session teardown and process
exit ``--reload`` every daemon the process drove, so a finished cron worker also stopped the daemon the
live gateway was driving. The daemon's own spawn tag names who started it; another process of this
install may stop it only once that starter is gone. A daemon without this install's tag is left alone.
``/browser connect|disconnect`` is unchanged: it stops every daemon the process drove.
"""
from __future__ import annotations

import os

from hermes_cli.process_identity import SPAWN_ENV_VAR, install_id, parse_spawn_tag, process_birth
from tools.browser_harness_dirs import daemon_env

# The spawn tag a daemon inherits from the CLI that starts it (``browser_use_cli._base_subprocess_env``).
_PURPOSE = "browser-harness-daemon"


def _ours_to_stop(pid: int) -> bool:
    """This process started ``pid``, or its starter is provably gone. Fails closed."""
    import psutil

    try:
        tag = parse_spawn_tag(psutil.Process(pid).environ().get(SPAWN_ENV_VAR))
    except (psutil.Error, OSError, SystemError):
        return False
    if tag is None or tag.purpose != _PURPOSE or tag.install != install_id():
        return False
    if tag.spawner_pid == os.getpid():  # our own pid: we started it, or that starter is gone
        return True
    try:
        maker = psutil.Process(tag.spawner_pid)
        if maker.status() == psutil.STATUS_ZOMBIE:
            return True
        return tag.spawner_create is not None and abs(process_birth(maker) - tag.spawner_create) >= 2.0
    except psutil.NoSuchProcess:  # ZombieProcess included
        return True
    except (psutil.Error, OSError):
        return False


def foreign_daemon(daemon: tuple[str, ...]) -> bool:
    """A live daemon that is not this process's to stop."""
    import psutil

    from tools.browser_use_cli import _published_daemon_pid

    pid = _published_daemon_pid(daemon_env({}, daemon))
    return pid is not None and psutil.pid_exists(pid) and not _ours_to_stop(pid)


def forget_foreign_daemons() -> None:
    """Untrack the daemons this process drove but may not stop, ahead of its exit sweep."""
    from tools import browser_use_cli

    with browser_use_cli._driven_daemons_lock:
        daemons = list(browser_use_cli._driven_daemons)
    browser_use_cli.forget_driven_daemons([d for d in daemons if foreign_daemon(d)])
