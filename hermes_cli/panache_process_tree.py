"""Stop een werker met al zijn kindprocessen (R25).

De maker kan een procesboom al stoppen (``agent.deadline.kill_process_tree``); dit geeft die
de vorm van ``os.kill``, zodat de kaartverdeler hem op dezelfde plek kan gebruiken.
"""
from __future__ import annotations


def kill_worker_tree(pid: int, signum: int) -> None:
    """Signal ``pid`` and every descendant, including ones that left its process group."""
    if not pid or pid <= 0:
        return
    from agent.deadline import kill_process_tree

    kill_process_tree(int(pid), sig=signum)
