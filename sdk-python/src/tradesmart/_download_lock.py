"""Process-wide registry of script-master downloads: one download per burst of callers.

Each script-master file a process downloads has one slot, keyed by (exchange code, base URL,
resolved target path): ``dir/../dir`` and a relative spelling give one slot, different folders
or base URLs give separate slots. A slot is kept for the life of the process and holds:

- ``thread_lock``: the lock sync callers take before downloading;
- ``last_success``: the event number at which the last successful download finished;
- ``last_forced_start``: the start event number of the latest-starting successful forced
  download (always the larger value: an earlier forced download may finish later);
- ``failures``: per kind (``full`` or ``conditional``), the last two failed downloads, each with
  its event number and a snapshot of its error; cleared by the next success. A download whose
  re-plan changed its caller's kind counts under both kinds.

Event numbers come from one process-wide counter (a counter, not a clock: Windows' monotonic
clock ticks every ~15.6 ms). A caller reads the counter on arrival (``arrival``), and
``settled`` then tells it whether a download recorded after its arrival already answers it, or
raises a copy of the later of two failures of its own kind recorded after its arrival (the
outage guard). That copy is a ``TradeSmartError`` built without ``__init__`` and carries nothing
from the client that downloaded: no ``__cause__``, ``__context__``, traceback or notes.

The coordinators ``run_async`` and ``run_sync`` run one caller's download through these rules:
an async caller waits while a download of its slot runs on its own event loop (one future per
(slot, loop), kept only while that download runs), a blocking caller takes the slot's thread
lock; either then re-checks, and downloads itself only when nothing answered it meanwhile.

All state sits behind one ``threading.Lock`` (``_guard``), held only for a few assignments,
never across I/O or an ``await``. A forked child starts with a fresh lock and an empty registry
(a parent thread may hold the lock or a slot's lock at the fork).
"""

from __future__ import annotations

import asyncio
import functools
import os
import threading
from collections.abc import Awaitable, Callable, Coroutine
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Literal

from tradesmart._logging import get_logger
from tradesmart._transport.sync_http import closed_error
from tradesmart.errors import TradeSmartError

Kind = Literal["full", "conditional"]
SlotKey = tuple[str, str, str]
Plan = tuple[dict[str, str], datetime]  # a download's extra headers and its ``now``
_Running = tuple[SlotKey, asyncio.AbstractEventLoop]

_log = get_logger("instruments")


def _no_failures() -> dict[Kind, list[tuple[int, TradeSmartError]]]:
    return {"full": [], "conditional": []}


@dataclass
class _Slot:
    """One script-master file's download history (see the module docstring)."""

    thread_lock: threading.Lock = field(default_factory=threading.Lock)
    last_success: int = 0
    last_forced_start: int = 0
    failures: dict[Kind, list[tuple[int, TradeSmartError]]] = field(default_factory=_no_failures)


_guard = threading.Lock()  # always read at call time: a forked child replaces it
_slots: dict[SlotKey, _Slot] = {}
_events = 0  # the last event number handed out
_waiting = 0  # callers waiting for another caller's download (async and sync)
# A future per (slot, loop) while a download runs there; resolved and removed when it ends.
_running: dict[_Running, asyncio.Future[None]] = {}
# Running download tasks (asyncio keeps only weak references); each removes itself when done.
_tasks: set[asyncio.Task[Path]] = set()


def slot_key(code: str, base_url: str, target: Path) -> SlotKey:
    """The slot of the script master ``target`` of exchange ``code`` from ``base_url``.

    Resolves ``target``, which touches the file system: async callers call it in a thread.
    """
    return (code, base_url, str(target.resolve()))


def _slot(key: SlotKey) -> _Slot:
    """The slot for ``key``, created when missing (``_guard`` held)."""
    slot = _slots.get(key)
    if slot is None:
        slot = _slots[key] = _Slot()
    return slot


def _next_event() -> int:
    """A new event number (``_guard`` held)."""
    global _events
    _events += 1
    return _events


def arrival() -> int:
    """The current event number: a caller's arrival."""
    with _guard:
        return _events


def begin() -> int:
    """A new event number: a download's start."""
    with _guard:
        return _next_event()


def waiting() -> int:
    """How many callers are waiting for another caller's download (tests and DEBUG)."""
    with _guard:
        return _waiting


def settled(key: SlotKey, *, since: int, force: bool, kind: Kind) -> bool:
    """Whether a download recorded after the arrival ``since`` already answers this caller.

    In order: not forced and a success after ``since`` → ``True``; forced and a successful
    forced download that started after ``since`` → ``True``; two failures of ``kind`` recorded
    after ``since`` → raise a fresh copy of the later one's error; else ``False``.
    """
    later: TradeSmartError | None = None
    with _guard:
        slot = _slots.get(key)
        if slot is None:
            return False
        done = (slot.last_forced_start if force else slot.last_success) > since
        if not done:
            failures = slot.failures[kind]
            if len(failures) == 2 and failures[0][0] > since:
                later = failures[1][1]
    name = Path(key[2]).name
    if done:
        _log.debug("script master %s already downloaded by another caller", name)
        return True
    if later is not None:
        _log.debug("raising the error of the last two failed script-master downloads of %s", name)
        raise copy_error(later) from None
    return False


def record(
    key: SlotKey,
    *,
    started: int,
    forced: bool,
    kind: Kind,
    error: BaseException | None,
    closed: bool,
    also: Kind | None = None,
) -> None:
    """Record the outcome of a download that started at event number ``started``.

    A success (``error`` is ``None``) clears both failure lists; an ``Exception`` of a client
    that was not closed is kept as a failure of ``kind`` (the last two per kind), and also of
    ``also`` when given (the downloader's own kind, when its re-plan changed the kind: a waiter
    of that kind would re-plan the same file state, so its attempt would be the same); anything
    else (an interrupt, a cancellation, a closed client's failure) is not recorded.
    """
    failure = snapshot(error) if isinstance(error, Exception) and not closed else None
    with _guard:
        number = _next_event()
        slot = _slot(key)
        if error is None:
            slot.last_success = number
            slot.failures = _no_failures()
            if forced:
                slot.last_forced_start = max(slot.last_forced_start, started)
        elif failure is not None:
            for each in {kind, also or kind}:
                slot.failures[each] = [*slot.failures[each], (number, failure)][-2:]


def snapshot(error: BaseException) -> TradeSmartError:
    """A client-free copy of ``error`` to keep: see ``copy_error``.

    An error that is not a ``TradeSmartError`` becomes a plain ``TradeSmartError`` naming only
    its type.
    """
    if isinstance(error, TradeSmartError):
        return copy_error(error)
    return TradeSmartError(f"script_master: download failed ({type(error).__name__})")


def copy_error(error: TradeSmartError) -> TradeSmartError:
    """A new error of the same type, ``args`` and fields, without calling ``__init__``.

    ``APIError`` and ``ResponseParseError`` take keyword-only arguments, so the copy is built
    with ``__new__``. Not copied: ``__cause__``, ``__context__``, the traceback and the notes.
    """
    cls = type(error)
    copy = cls.__new__(cls)
    copy.args = error.args
    copy.__dict__.update({k: v for k, v in vars(error).items() if k != "__notes__"})
    return copy


# --- coordinators -----------------------------------------------------------------------------


def kind_of(plan: Plan) -> Kind:
    """A plan's kind: ``conditional`` when it sends ``If-Modified-Since``, else ``full``."""
    return "conditional" if plan[0] else "full"


def _count_waiting(delta: int) -> None:
    global _waiting
    with _guard:
        _waiting += delta


def _found_fresh(key: SlotKey, kind: Kind) -> None:
    """A re-plan found the file fresh, written by another writer (for example another process,
    a client of another server on the same folder, or a download of this slot on another event
    loop or by a sync caller): a success, so every earlier arrival is answered in one pass
    instead of each waiter re-planning in turn."""
    record(key, started=begin(), forced=False, kind=kind, error=None, closed=False)


def _release(running: _Running, future: asyncio.Future[None]) -> None:
    """End a download's wait (on its loop): unregister ``future`` if still current, resolve it."""
    with _guard:
        if _running.get(running) is future:
            del _running[running]
    if not future.done():
        future.set_result(None)


def _finished(
    running: _Running,
    future: asyncio.Future[None],
    started: int,
    forced: bool,
    kind: Kind,
    also: Kind,
    is_closed: Callable[[], bool],
    task: asyncio.Task[Path],
) -> None:
    """Done callback of a download task: record its outcome, consume it, end the wait.

    ``kind`` is the kind of the plan fetched, ``also`` the downloading caller's own kind (see
    ``record``). ``cancelled()`` is checked before ``exception()``, so asyncio logs nothing for
    a failed download whose caller is gone; a cancelled download (its loop shutting down) is
    not recorded as a failure.
    """
    with _guard:
        _tasks.discard(task)
    try:
        error = asyncio.CancelledError() if task.cancelled() else task.exception()
        closed = is_closed()
        record(
            running[0],
            started=started,
            forced=forced,
            kind=kind,
            error=error,
            closed=closed,
            also=also,
        )
    finally:
        _release(running, future)


async def run_async(
    key: SlotKey,
    *,
    since: int,
    force: bool,
    kind: Kind,
    target: Path,
    is_closed: Callable[[], bool],
    replan: Callable[[], Awaitable[Plan | None]],
    fetch: Callable[[Plan], Coroutine[Any, Any, Path]],
) -> Path:
    """One async caller's download of ``target`` (slot ``key``): the spec's steps 3-5.

    ``since`` is the caller's arrival and ``kind`` the kind of its first plan. While a download
    of the slot runs on this event loop the caller waits for it, then checks again. Otherwise it
    re-plans (``None``: the file is fresh, recorded as a success) and runs ``fetch`` as a task
    on this loop that goes on to its end even if this caller is cancelled (D3). A failure is
    recorded under the re-plan's kind and, when that differs, under ``kind`` too.
    """
    loop = asyncio.get_running_loop()
    running: _Running = (key, loop)
    while True:
        if settled(key, since=since, force=force, kind=kind):
            return target
        with _guard:
            other = _running.get(running)
            if other is None:  # no await since the check: two callers never both start
                future: asyncio.Future[None] = loop.create_future()
                _running[running] = future
                break
        _count_waiting(1)
        try:
            await asyncio.wait({other})  # not ``await other``: a cancelled waiter cancels nothing
        finally:
            _count_waiting(-1)
    taken = False  # True once the download task ends the wait
    try:
        if is_closed():
            raise closed_error()
        plan = await replan()
        if plan is None:
            _found_fresh(key, kind)
            return target
        started = begin()
        task = loop.create_task(fetch(plan))
        with _guard:
            _tasks.add(task)
        task.add_done_callback(
            functools.partial(
                _finished, running, future, started, force, kind_of(plan), kind, is_closed
            )
        )
        taken = True
        return await asyncio.shield(task)
    finally:
        if not taken:
            _release(running, future)


def run_sync(
    key: SlotKey,
    *,
    since: int,
    force: bool,
    kind: Kind,
    target: Path,
    is_closed: Callable[[], bool],
    replan: Callable[[], Plan | None],
    fetch: Callable[[Plan], Path],
) -> Path:
    """One blocking caller's download of ``target`` (slot ``key``), as ``run_async`` does it
    but under the slot's thread lock, waited for in slices of 1 s (so Ctrl+C works on Windows).
    """
    if settled(key, since=since, force=force, kind=kind):
        return target
    with _guard:
        lock = _slot(key).thread_lock
    acquired = False
    _count_waiting(1)
    counted = True
    try:
        while not acquired:
            acquired = lock.acquire(timeout=1.0)
        _count_waiting(-1)
        counted = False
        if settled(key, since=since, force=force, kind=kind):
            return target
        if is_closed():
            raise closed_error()
        plan = replan()
        if plan is None:
            _found_fresh(key, kind)
            return target
        started = begin()
        try:
            path = fetch(plan)
        except Exception as exc:
            closed = is_closed()
            record(
                key,
                started=started,
                forced=force,
                kind=kind_of(plan),
                error=exc,
                closed=closed,
                also=kind,
            )
            raise
        record(key, started=started, forced=force, kind=kind_of(plan), error=None, closed=False)
        return path
    finally:
        if counted:
            _count_waiting(-1)
        if acquired:
            lock.release()


def clear() -> None:
    """Forget every slot and running download, reset the counters (tests and forked children)."""
    global _events, _waiting
    with _guard:
        _slots.clear()
        _running.clear()
        _tasks.clear()
        _events = 0
        _waiting = 0


def _reset_after_fork() -> None:
    """In a forked child: a fresh lock and an empty registry (the parent's threads are gone)."""
    global _guard
    _guard = threading.Lock()
    clear()


if hasattr(os, "register_at_fork"):
    os.register_at_fork(after_in_child=_reset_after_fork)
