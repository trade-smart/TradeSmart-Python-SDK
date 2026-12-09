"""Process-wide cache of the parsed script master: option, future and per-symbol rows.

The index depends only on the file, never on the client, and one parse of a production NFO
master keeps ~88 MB; a service holding thousands of clients must not hold thousands of copies.
So one ``ContractIndex`` is kept per (exchange, resolved script-master path) in the process,
shared by every ``TradeSmart``, ``AsyncTradeSmart`` and stream. Folders spelled differently
(``dir/../dir``, a relative path) give one entry; different folders give separate entries.

The registry holds a finished index weakly; each client's (or stream's) ``ContractCache`` /
``AsyncContractCache`` holds the index it last got per exchange. So live clients share one copy,
and an index no client holds any more is freed (a later client parses the file again); an entry
whose index was freed is dropped by the next parse claimed.

An entry is validated by the file's ``FileKey`` (resolved path, ``st_mtime_ns``, size): a daily
refresh (or ``download_instruments(force=True)``) changes the key, the old entry is dropped and
the file is parsed again. At most one finished index and one parse in flight per entry. The key
is read before the file, the parse reads the resolved file the key was taken from, and a parse is
stored only under its own key and only while it is still the entry's parse in flight, so an index
built from an old file is never stored under a newer file's key. ``instruments()`` does
not use this cache; it returns a fresh list.

A sync caller parses on its own thread; an async caller's parse runs on a daemon thread of its
own (never the loop's default executor, where sync callers waiting on that parse could take
every worker). A forked child starts with a fresh lock and no parse in flight.

The index is read-only (``build_contract_index`` returns ``MappingProxyType`` tables and rows);
the row views sit over the loader's dicts, so it stays read-only only because ``_run_parse``
keeps no reference to the list it loaded.
"""

from __future__ import annotations

import asyncio
import concurrent.futures
import contextlib
import functools
import os
import threading
import weakref
from dataclasses import dataclass
from pathlib import Path

from tradesmart import instruments
from tradesmart._option_contracts import ContractIndex, build_contract_index

FileKey = tuple[str, int, int]
SlotKey = tuple[str, str]

PARSE_THREAD_NAME = "tradesmart-contract-parse"


def file_key(path: Path) -> FileKey:
    """Resolved path, modification time (ns) and size of ``path``."""
    resolved = path.resolve()
    stat = resolved.stat()
    return (str(resolved), stat.st_mtime_ns, stat.st_size)


def slot_key(exchange: str, path: Path) -> SlotKey:
    """The registry entry of ``exchange``'s script master at ``path``."""
    return (exchange.strip().upper(), str(path.resolve()))


@dataclass
class _Slot:
    """One registry entry: the finished index (held weakly) and the parse in flight."""

    entry: tuple[FileKey, weakref.ref[ContractIndex]] | None = None
    pending: tuple[FileKey, concurrent.futures.Future[ContractIndex]] | None = None

    def index(self, key: FileKey) -> ContractIndex | None:
        """The finished index for ``key`` if a client still holds it."""
        if self.entry is None or self.entry[0] != key:
            return None
        return self.entry[1]()

    def empty(self) -> bool:
        return self.pending is None and (self.entry is None or self.entry[1]() is None)


_registry: dict[SlotKey, _Slot] = {}
_guard = threading.Lock()  # always read at call time: a forked child replaces it


def clear() -> None:
    """Forget every entry (tests only)."""
    with _guard:
        _registry.clear()


def _drop_empty_slots() -> None:
    """Remove the entries with no live index and no parse in flight (``_guard`` held)."""
    for slot in [slot for slot, state in _registry.items() if state.empty()]:
        del _registry[slot]


def _after_fork() -> None:
    """In a forked child: a fresh lock and no parse in flight (their threads stayed behind)."""
    global _guard
    _guard = threading.Lock()
    for state in _registry.values():
        state.pending = None
    _drop_empty_slots()


if hasattr(os, "register_at_fork"):
    os.register_at_fork(after_in_child=_after_fork)


def _claim(
    slot: SlotKey, key: FileKey
) -> ContractIndex | tuple[concurrent.futures.Future[ContractIndex], bool]:
    """The finished index for ``key``, or the parse to wait on and whether the caller runs it.

    ``(future, False)``: a parse of the same key is in flight; join it. ``(future, True)``: the
    slot's old index is dropped (never two copies of one entry) and the caller owns the new
    parse, which it must settle with ``_run_parse``. A settled parse still marked in flight
    (its owner was interrupted before it could clear it) counts as absent, and so does an index
    no client holds any more. An interrupt after the parse was claimed, before it is handed to
    the caller, settles it as interrupted (its joiners retry).
    """
    future: concurrent.futures.Future[ContractIndex] | None = None
    try:
        with _guard:
            state = _registry.setdefault(slot, _Slot())
            index = state.index(key)
            if index is not None:
                return index
            if (
                state.pending is not None
                and state.pending[0] == key
                and not state.pending[1].done()
            ):
                return (state.pending[1], False)
            future = concurrent.futures.Future()
            future.set_running_or_notify_cancel()  # nobody can cancel a shared parse
            state.entry = None
            state.pending = (key, future)
            _drop_empty_slots()
    except BaseException:
        if future is not None and not future.done():
            _settle(slot, key, future, _interrupted())
        raise
    return (future, True)


def _run_parse(
    slot: SlotKey, key: FileKey, future: concurrent.futures.Future[ContractIndex], path: Path
) -> None:
    """Parse ``path`` and settle ``future``; store the index if it is still the slot's parse.

    The future is settled whatever happens. A ``BaseException`` that is not an ``Exception``
    (``KeyboardInterrupt``) still frees the slot and reaches every waiter, then propagates.
    """
    outcome: ContractIndex | BaseException = _interrupted()
    try:
        outcome = build_contract_index(instruments.load(path))
    except Exception as exc:
        outcome = exc
    except BaseException as exc:
        outcome = exc
        raise
    finally:
        _settle(slot, key, future, outcome)


def _settle(
    slot: SlotKey,
    key: FileKey,
    future: concurrent.futures.Future[ContractIndex],
    outcome: ContractIndex | BaseException,
) -> None:
    """Clear ``future`` from its slot (storing an index under its own key), then resolve it.

    The registry keeps the index weakly; ``future`` holds it until every waiter has it. A slot
    left with nothing is removed. The future is resolved even when waiting for the lock is
    interrupted.
    """
    try:
        with _guard:
            state = _registry.get(slot)
            if state is not None and state.pending is not None and state.pending[1] is future:
                state.pending = None
                if isinstance(outcome, ContractIndex):
                    state.entry = (key, weakref.ref(outcome))
                elif state.empty():
                    del _registry[slot]
    finally:
        if not future.done():
            if isinstance(outcome, ContractIndex):
                future.set_result(outcome)
            else:
                future.set_exception(outcome)


class _Interrupted(RuntimeError):
    """The error of a parse that was never run to its end (its owner was interrupted)."""


def _interrupted() -> BaseException:
    return _Interrupted("the script master parse was interrupted")


def _settle_if_abandoned(
    slot: SlotKey,
    key: FileKey,
    claimed: ContractIndex | tuple[concurrent.futures.Future[ContractIndex], bool],
) -> None:
    """Settle a parse its owner claimed but left unsettled (interrupted around ``_run_parse``).

    Its waiters then retry instead of waiting forever.
    """
    if isinstance(claimed, tuple) and claimed[1] and not claimed[0].done():
        _settle(slot, key, claimed[0], _interrupted())


class _ClientHold:
    """One client's (or stream's) strong references: the index it last got, per exchange."""

    def __init__(self) -> None:
        self._held: dict[str, ContractIndex] = {}

    def _keep(self, slot: SlotKey, index: ContractIndex) -> ContractIndex:
        self._held[slot[0]] = index
        return index


class ContractCache(_ClientHold):
    """A ``TradeSmart`` client's view of the shared cache: concurrent first calls parse once."""

    def get(self, exchange: str, path: Path) -> ContractIndex:
        slot = slot_key(exchange, path)
        while True:
            # The key is read before the file, and the parse reads the file the key was taken
            # from: content newer than its key only costs a re-parse.
            key = file_key(path)
            claimed = _claim(slot, key)
            try:
                if isinstance(claimed, ContractIndex):
                    return self._keep(slot, claimed)
                future, owner = claimed
                if owner:
                    _run_parse(slot, key, future, Path(key[0]))
                    return self._keep(slot, future.result())
                if future.exception() is None:
                    return self._keep(slot, future.result())
                # The parse this caller joined failed, however: retry after a fresh stat, as a
                # waiting thread always has. Only a parse's owner raises its error.
            finally:
                _settle_if_abandoned(slot, key, claimed)


class AsyncContractCache(_ClientHold):
    """An ``AsyncTradeSmart`` client's (or stream's) view: one parse per entry, on its own thread.

    Callers on any event loop, and sync callers, await the same parse (a future that belongs to
    no loop). A cancelled caller does not cancel it: the parse finishes, and its client keeps the
    index for its next call. A failed parse reaches every caller waiting on it and is retried by
    the next call. Another thread's interrupt (a ``BaseException`` that is not an ``Exception``,
    or a parse its owner never ran to its end) is never raised into a caller that did not own
    the parse: it retries.
    """

    async def get(self, exchange: str, path: Path) -> ContractIndex:
        while True:
            # The stat runs off the loop; the parse reads the file the key was taken from.
            key, slot = await asyncio.to_thread(_keys, exchange, path)
            claimed = _claim(slot, key)
            try:
                if isinstance(claimed, ContractIndex):
                    return self._keep(slot, claimed)
                future, owner = claimed
                if owner:
                    _start_parse(slot, key, future)
            except BaseException:
                # Interrupted before the parse thread runs: its joiners retry, nobody hangs.
                _settle_if_abandoned(slot, key, claimed)
                raise
            try:
                index = await asyncio.shield(asyncio.wrap_future(future))
            except BaseException as exc:
                if not future.done() or future.exception() is not exc:
                    # This caller was cancelled, not the parse: its client keeps the result.
                    held = self._held.get(slot[0])
                    future.add_done_callback(functools.partial(self._adopt, slot, held))
                    raise
                if owner or not _retry_after(exc):
                    raise
                continue
            return self._keep(slot, index)

    def _adopt(
        self,
        slot: SlotKey,
        held: ContractIndex | None,
        future: concurrent.futures.Future[ContractIndex],
    ) -> None:
        """Keep a cancelled call's parse, unless the client got another index since."""
        if future.exception() is None and self._held.get(slot[0]) is held:
            self._keep(slot, future.result())


def _keys(exchange: str, path: Path) -> tuple[FileKey, SlotKey]:
    return file_key(path), slot_key(exchange, path)


def _start_parse(
    slot: SlotKey, key: FileKey, future: concurrent.futures.Future[ContractIndex]
) -> None:
    """Run the claimed parse on a daemon thread of its own, not the loop's default executor.

    Sync callers waiting on this parse may fill that executor; a parse queued behind them would
    never run. A thread that cannot be built or started settles the parse as interrupted (its
    joiners retry) and the error reaches the owner.
    """
    try:
        thread = threading.Thread(
            target=_parse_off_the_loop,
            args=(slot, key, future, Path(key[0])),
            name=PARSE_THREAD_NAME,
            daemon=True,
        )
        thread.start()
    except BaseException:
        _settle(slot, key, future, _interrupted())
        raise


def _parse_off_the_loop(
    slot: SlotKey, key: FileKey, future: concurrent.futures.Future[ContractIndex], path: Path
) -> None:
    # Whatever the parse raises reaches its callers through ``future``.
    with contextlib.suppress(BaseException):
        _run_parse(slot, key, future, path)


def _retry_after(exc: BaseException) -> bool:
    """Whether a caller that joined a parse retries rather than raising the parse's ``exc``.

    An interrupt from another thread, or the placeholder of a parse its owner never ran, is
    retried after a fresh stat; an ordinary error reaches every waiter.
    """
    return isinstance(exc, _Interrupted) or not isinstance(exc, Exception)
