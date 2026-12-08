"""Response limits: a size cap and a total deadline for every body read.

REST replies are capped at ``MAX_RESPONSE_BYTES`` and must finish within
``DEADLINE_FACTOR * read_timeout`` (httpx's read timeout restarts with every chunk, so a body
dripping slowly would never time out). Script-master downloads have their own cap and deadline,
and the unpacked script master its own cap. The values are fixed by the SDK, not settings.
"""

from __future__ import annotations

from collections.abc import AsyncIterable, Callable, Iterable
from typing import Literal

MAX_RESPONSE_BYTES = 32 * 1024 * 1024
"""The largest REST response body read (decoded bytes)."""

DEADLINE_FACTOR = 6
"""A REST response (headers and body) must finish within this many ``read_timeout``."""

MAX_SCRIPT_MASTER_BYTES = 256 * 1024 * 1024
"""The largest script-master download read (decoded bytes)."""

MAX_UNPACKED_BYTES = 512 * 1024 * 1024
"""The largest unpacked script-master file."""

SCRIPT_MASTER_DEADLINE = 300.0
"""Seconds for one script-master download, headers and body."""

LimitKind = Literal["ResponseTooLarge", "ResponseDeadlineExceeded"]


class BodyLimitError(Exception):
    """A body passed its size cap or its deadline; ``kind`` names which."""

    def __init__(self, kind: LimitKind) -> None:
        super().__init__(kind)
        self.kind: LimitKind = kind


def _check(total: int, *, max_bytes: int, deadline: float, clock: Callable[[], float]) -> None:
    if total > max_bytes:
        raise BodyLimitError("ResponseTooLarge")
    if clock() > deadline:
        raise BodyLimitError("ResponseDeadlineExceeded")


def read_body(
    chunks: Iterable[bytes], *, max_bytes: int, deadline: float, clock: Callable[[], float]
) -> bytes:
    """Join ``chunks``; ``BodyLimitError`` once they pass ``max_bytes`` or ``clock()`` passes
    ``deadline`` (an absolute ``clock()`` value), checked after each chunk."""
    parts: list[bytes] = []
    total = 0
    for chunk in chunks:
        total += len(chunk)
        _check(total, max_bytes=max_bytes, deadline=deadline, clock=clock)
        parts.append(chunk)
    return b"".join(parts)


async def aread_body(
    chunks: AsyncIterable[bytes], *, max_bytes: int, deadline: float, clock: Callable[[], float]
) -> bytes:
    """The async ``read_body``."""
    parts: list[bytes] = []
    total = 0
    async for chunk in chunks:
        total += len(chunk)
        _check(total, max_bytes=max_bytes, deadline=deadline, clock=clock)
        parts.append(chunk)
    return b"".join(parts)
