"""Raise the process's open-file limit for sharded stores (Linux, macOS)."""

from __future__ import annotations

import logging
from typing import Optional

log = logging.getLogger(__name__)

#: Soft limit to ask for. Handles are used only as shards open, so asking for
#: plenty costs nothing.
_TARGET = 65536
#: Handles one open shard needs: 17.5 measured per shard on a 101-shard store.
_PER_SHARD = 20
#: Handles for everything else in the process (sockets, logs, modules).
_BASE = 128


def ensure_for_shards(n_shards: int) -> Optional[int]:
    """Raise the soft ``RLIMIT_NOFILE`` toward 65536, never past the hard limit.

    Linux starts a process at a soft limit of 1024, which a store of about 55
    shards uses up. A process may raise its own soft limit without privileges.
    A limit already at 65536 or above is left alone. Logs a warning when the
    result is still too low for ``n_shards``. Returns the soft limit in effect,
    or None where the platform has no such limit (Windows).
    """
    try:
        import resource
    except ImportError:
        return None

    which, inf = resource.RLIMIT_NOFILE, resource.RLIM_INFINITY
    soft, hard = resource.getrlimit(which)
    if soft == inf:
        return soft
    want = _TARGET if hard == inf else min(_TARGET, hard)
    # macOS can report an unlimited hard limit and still refuse a high value.
    while want > soft:
        try:
            resource.setrlimit(which, (want, hard))
        except (ValueError, OSError):
            want //= 2
            continue
        log.info("open-file limit raised from %d to %d for %d shards", soft, want, n_shards)
        soft = want
        break
    need = _BASE + _PER_SHARD * n_shards
    if soft < need:
        log.warning(
            "open-file limit is %d, but %d shards need about %d; queries may fail with "
            "'Too many open files'. Raise the hard limit (ulimit -Hn, or LimitNOFILE= "
            "in a systemd unit).", soft, n_shards, need)
    return soft
