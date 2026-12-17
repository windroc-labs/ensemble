"""Waits retried until a deadline."""

import fcntl
import time
from collections.abc import Callable
from typing import IO, Any

LOCK_POLL = 0.05


def poll_until(
    done: Callable[[], bool], timeout: float, *, retrying: Callable[[], None] | None = None
) -> bool:
    """Whether done() held within `timeout` s: tried at once, then every LOCK_POLL s after
    `retrying()`.
    """
    deadline = time.monotonic() + timeout
    while not done():
        if time.monotonic() >= deadline:
            return False
        time.sleep(LOCK_POLL)
        if retrying is not None:
            retrying()
    return True


def flock_within(
    fd: int | IO[Any],
    mode: int,
    timeout: float,
    *,
    retrying: Callable[[], None] | None = None,
) -> bool:
    """poll_until of flock `mode` on `fd`."""

    def taken() -> bool:
        try:
            fcntl.flock(fd, mode | fcntl.LOCK_NB)
        except BlockingIOError:
            return False
        return True

    return poll_until(taken, timeout, retrying=retrying)
