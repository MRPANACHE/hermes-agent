"""Keep a worker's compaction from keying the whole chat while it holds the writer.

The owner's compaction and the runtime mutation check the stored display keys on a pooled reader before
their write. The ``compression.archive`` receipt did not, so it walked every body of the chat inside the
transaction and other writes (a cron submit) ran out of patience behind it."""

from functools import partial

from ..conversation._store.display_reconcile import check_display_keys


def with_display_precheck(holder, session_id, operation, handlers):
    """*handlers* with the archive handler bound to a key check made outside the write."""
    if operation != 'compression.archive':
        return handlers
    return {**handlers, operation: partial(handlers[operation], display_check=check_display_keys(holder, session_id))}
