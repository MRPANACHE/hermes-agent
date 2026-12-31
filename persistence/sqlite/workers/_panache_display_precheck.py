"""Keep a worker's compaction from keying the whole chat while it holds the writer.

The owner's compaction and the runtime mutation check the stored display keys on a pooled reader before
their write. The ``compression.archive`` receipt did not, so it walked every body of the chat inside the
transaction and other writes (a cron submit) ran out of patience behind it."""

from contextvars import ContextVar

from ..conversation._store.display_reconcile import check_display_keys

_CHECK = ContextVar('panache_display_check', default=None)


def with_display_precheck(holder, session_id, operation, payload, handlers):
    """*handlers* with the archive run under a key check made outside the write.

    A running chat's compaction names the rows it replaces. A payload that names none is left as it is."""
    if operation != 'compression.archive' or not isinstance(payload, dict) or all(
            payload.get(field) is None for field in ('watermark', 'covered_ids', 'held_for_cas')):
        return handlers
    check, archive = check_display_keys(holder, session_id), handlers[operation]

    def checked(*args):
        token = _CHECK.set(check)
        try:
            return archive(*args)
        finally:
            _CHECK.reset(token)
    return {**handlers, operation: checked}


def current_display_check():
    """The key check of the archive being written on this thread, or ``None``: the write walks the chat."""
    return _CHECK.get()
