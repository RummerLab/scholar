"""Wall-clock limit that also interrupts library code retrying forever (scholarly on 403)."""

import logging
import signal
import threading
from contextlib import contextmanager
from typing import Any, Iterator

# Raise again if something swallowed the first one.
_REPEAT_SECONDS = 30.0

logger = logging.getLogger(__name__)


class TimeLimitExceeded(BaseException):
    """Not an ``Exception``: scholarly and our retry helpers catch those and carry on."""


@contextmanager
def time_limit(seconds: float) -> Iterator[None]:
    """Raise ``TimeLimitExceeded`` in the block after ``seconds``; 0 or less means no limit.

    Uses SIGALRM, so it needs Unix and the main thread; elsewhere the block runs unlimited.
    """
    if seconds <= 0:
        yield
        return
    if (
        not hasattr(signal, "setitimer")
        or threading.current_thread() is not threading.main_thread()
    ):
        logger.warning("Time limit needs SIGALRM on the main thread; running without one")
        yield
        return

    def expire(signum: int, frame: Any) -> None:
        raise TimeLimitExceeded

    previous = signal.signal(signal.SIGALRM, expire)
    try:
        signal.setitimer(signal.ITIMER_REAL, seconds, _REPEAT_SECONDS)
        yield
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
        signal.signal(signal.SIGALRM, previous)
