"""Hold scheduled work back while the computer has only just woken up.

macOS wakes by itself for a few seconds at a time. Work started in such a wake
is cut off half way: on 2026-12-19 a push started at 09:02:59, the Mac slept
five seconds later and the model connection was dead when it woke.
"""
import time

SLEEP_SECONDS = 30
SETTLE_SECONDS = 60


class WakeGuard:
    """`ready()` is False until the computer has stayed awake for a minute.

    On macOS `time.monotonic()` stands still during sleep and the wall clock
    does not, so the growth of their difference is the time slept. It is
    measured across a long-running step too. Where both clocks run through
    sleep the guard simply never holds anything back.
    """

    def __init__(self, *, wall=time.time, awake=time.monotonic):
        self.wall, self.awake = wall, awake
        self.offset = wall() - awake()
        self.settled_at = awake()

    def ready(self):
        offset, awake = self.wall() - self.awake(), self.awake()
        if offset - self.offset > SLEEP_SECONDS:
            self.settled_at = awake + SETTLE_SECONDS
        self.offset = offset
        return awake >= self.settled_at
