"""One order-call pacer per UAT matrix session (live smoke run, 2026-11-13; order rate 600 design
of 2026-12-05 §5.3).

TradeSmart's API order check (``ALGO_CHK: More than 10 orders received in the previous second``)
counts every state-changing call of the user: place, modify, cancel, exit (and the GTT writes),
and the per-minute order limit (600 since 2026-12-05) counts modifies and cancels too. So the
matrix paces them all here, in two rolling windows over every order call of the session:

- **per second**: at most ``ORDER_CALLS_PER_SECOND`` (6; at 8 one ALGO_CHK refusal was still
  seen, 13 Nov 2026). Only the owner's mock-only rate switch (mock-session design §9 R1) changes
  it: ``order_calls_per_second(N, switched=True)``, up to 9. The default 600 never makes the
  matrix faster per second.
- **per minute**: at most ``pace_per_minute(N)`` (90 % of the run's order rate N; 540 at the
  default 600) of every order call: place (a sliced place counts its slices), modify, cancel,
  exit, and the GTT, OCO and iceberg writes (their server-side count is unknown; counting them
  only slows the matrix).

Every never-resend wrapper of ``calls.py`` / ``calls_async.py`` (the GTT wrappers included) waits
on the session's pacer before its intent is written, never between the SDK call and its
outcome. A sliced place counts as its slice count (``max_slices``).

Thread-safe (one lock around a short window check); the async wrappers sleep with the given
coroutine (``asyncio.sleep`` for a real session), never blocking the event loop.
"""

from __future__ import annotations

import threading
import time
from collections import deque
from collections.abc import Awaitable, Callable

from tests.live_orders.mock_session import DEFAULT_ORDER_RATE

ORDER_CALLS_PER_SECOND = 6  # TradeSmart allows 10 per second (ALGO_CHK); 8 still tripped it once
# With the owner's mock-only rate switch (mock-session design §9 R1 addendum, owner 2026-11-28)
# the pace follows the switch's order rate N: ``max(6, ceil(N / 60))``, at most 9 (one below
# TradeSmart's 10 without an algo id; 9 * 60 = 540, the run's per-minute pace at 600). Without
# the switch it stays 6 at any N, the default 600 included (order rate 600 design §5.3).
MAX_ORDER_CALLS_PER_SECOND = 9
WINDOW_SECONDS = 1.0
MINUTE_SECONDS = 60.0


def order_calls_per_second(order_rate: int, *, switched: bool) -> int:
    """The session order pacer's calls per second: 6 without the owner's rate switch (any N);
    with it, for the switch's N, ``max(6, ceil(N / 60))``, at most 9 (6 up to 360, 9 from 481)."""
    if not switched:
        return ORDER_CALLS_PER_SECOND
    return min(MAX_ORDER_CALLS_PER_SECOND, max(ORDER_CALLS_PER_SECOND, -(-order_rate // 60)))


def pace_per_minute(order_rate: int) -> int:
    """The run's order calls per minute for the clients' ``order_rate_limit_per_minute``: 90 %
    of it, rounded down (600 -> 540; mock-session design §9 R1). Every order call counts."""
    return order_rate * 9 // 10


ORDER_CALLS_PER_MINUTE = pace_per_minute(DEFAULT_ORDER_RATE)  # 540


MIN_SLEEP = 0.001  # a fake clock still moves on when float rounding leaves a tiny wait


def _wait_in(stamps: deque[float], limit: int, window: float, now: float, n: int) -> float:
    """How long until ``n`` more calls fit ``limit`` in ``window`` (0.0: now). Drops the stamps
    that left the window. A weight above the limit waits for an empty window."""
    while stamps and now - stamps[0] >= window:
        stamps.popleft()
    over = len(stamps) - max(limit - n, 0)
    if over <= 0:
        return 0.0
    return stamps[over - 1] + window - now


class OrderPacer:
    """Two rolling windows over this session's state-changing calls: ``per_second`` in any
    second and ``per_minute`` in any 60 s (``None``: no minute window)."""

    def __init__(
        self,
        *,
        per_second: int = ORDER_CALLS_PER_SECOND,
        per_minute: int | None = ORDER_CALLS_PER_MINUTE,
        window: float = WINDOW_SECONDS,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        self.per_second = per_second
        self.per_minute = per_minute
        self.window = window
        self.clock = clock
        self.sleep = sleep
        self._stamps: deque[float] = deque()
        self._minute: deque[float] = deque()
        self._lock = threading.Lock()

    def _delay(self, now: float, n: int) -> float:
        """How long until ``n`` more calls fit both windows (under the lock)."""
        delay = _wait_in(self._stamps, self.per_second, self.window, now, n)
        if self.per_minute is not None:
            delay = max(delay, _wait_in(self._minute, self.per_minute, MINUTE_SECONDS, now, n))
        return delay

    def reserve(self, n: int = 1) -> float:
        """Count ``n`` calls now and return 0.0 when they fit both windows; else count nothing
        and return how long to wait. A weight above a limit waits for that window to empty."""
        if n < 1:
            raise ValueError(f"an order call counts at least 1, got {n}")
        with self._lock:
            now = self.clock()
            delay = self._delay(now, n)
            if delay > 0.0:
                return delay
            self._stamps.extend([now] * n)
            if self.per_minute is not None:
                self._minute.extend([now] * n)
            return 0.0

    def wait_for_room(self, n: int = 1) -> None:
        """Block until ``n`` more calls would fit, counting nothing (a caller that must not hold
        a fresh price across a long wait waits here first; its call still waits in ``wait``)."""
        while True:
            with self._lock:
                delay = self._delay(self.clock(), n)
            if delay <= 0.0:
                return
            self.sleep(max(delay, MIN_SLEEP))

    def wait(self, n: int = 1) -> None:
        """Block until ``n`` more calls fit the windows, then count them."""
        while (delay := self.reserve(n)) > 0.0:
            self.sleep(max(delay, MIN_SLEEP))

    async def wait_async(self, n: int, sleep: Callable[[float], Awaitable[None]]) -> None:
        """``wait`` for the async wrappers: sleeps with ``sleep`` (never blocks the loop)."""
        while (delay := self.reserve(n)) > 0.0:
            await sleep(max(delay, MIN_SLEEP))
