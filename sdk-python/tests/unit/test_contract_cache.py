"""The process-wide registry of parsed script masters (``tradesmart._contract_cache``).

Small NFO masters are real files; every parse is counted by patching ``instruments.load``, the
one the registry calls. The autouse ``_shared_contract_cache`` fixture in ``tests/conftest.py``
empties the registry before and after each test. A parse is held mid-flight on an event in the
patched ``load``; every wait and join has a timeout, so a bug fails instead of hanging.
"""

from __future__ import annotations

import asyncio
import concurrent.futures
import gc
import os
import signal
import threading
import time
import warnings
import weakref
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

import tradesmart.instruments as instruments_module
from tests.integration.test_option_contract_cache import bump, write_master
from tests.integration.test_option_greeks_client import ROWS, _row
from tradesmart import _contract_cache as cc
from tradesmart._contract_cache import AsyncContractCache, ContractCache, file_key, slot_key
from tradesmart._option_contracts import ContractIndex

ADDED_SYMBOL = "NIFTY26NOV26C24100"
ADDED = _row(ADDED_SYMBOL, "2005", "OPTIDX", "26-NOV-2026", "CE", "24100")
JOIN_TIMEOUT = 5.0


class Loads:
    """Counts ``instruments.load`` calls; the first one can be held, delayed or made to fail.

    The file is read before the hold, so a held parse keeps the rows of the file it opened.
    """

    def __init__(self) -> None:
        self.count = 0
        self.threads: list[int] = []
        self.names: list[str] = []
        self.delay = 0.0
        self.fail_first: BaseException | None = None
        self.hold_first: threading.Event | None = None
        self.started = threading.Event()
        self._lock = threading.Lock()

    def wrap(self, real: Callable[[Path], Any]) -> Callable[[Path], Any]:
        def spy(path: Path) -> Any:
            with self._lock:
                self.count += 1
                self.threads.append(threading.get_ident())
                self.names.append(threading.current_thread().name)
                first = self.count == 1
            rows = real(path)
            self.started.set()
            if first and self.hold_first is not None:
                assert self.hold_first.wait(JOIN_TIMEOUT)
            if self.delay:
                time.sleep(self.delay)
            if first and self.fail_first is not None:
                raise self.fail_first
            return rows

        return spy


@pytest.fixture
def loads(monkeypatch: pytest.MonkeyPatch) -> Loads:
    counter = Loads()
    monkeypatch.setattr(instruments_module, "load", counter.wrap(instruments_module.load))
    return counter


@pytest.fixture
def master(tmp_path: Path) -> Path:
    return write_master(tmp_path / "NFO_symbols.txt", ROWS)


def stored(path: Path) -> ContractIndex | None:
    """The live index the registry holds for NFO at ``path`` (``None``: no entry, or freed)."""
    state = cc._registry.get(slot_key("NFO", path))
    return None if state is None or state.entry is None else state.entry[1]()


def in_flight(path: Path) -> bool:
    """Whether the registry has a parse in flight for NFO at ``path``."""
    state = cc._registry.get(slot_key("NFO", path))
    return state is not None and state.pending is not None


class Joins:
    """Counts callers that joined a parse in flight; keeps the futures of the parses claimed."""

    def __init__(self) -> None:
        self.count = 0
        self.owned: list[concurrent.futures.Future[ContractIndex]] = []
        self._changed = threading.Condition()

    def note(self, claimed: Any) -> None:
        if isinstance(claimed, tuple):
            with self._changed:
                if claimed[1]:
                    self.owned.append(claimed[0])
                else:
                    self.count += 1
                    self._changed.notify_all()

    def wait(self, timeout: float, count: int = 1) -> bool:
        """Whether ``count`` callers joined a parse in flight within ``timeout`` seconds."""
        with self._changed:
            return self._changed.wait_for(lambda: self.count >= count, timeout)


@pytest.fixture
def joins(monkeypatch: pytest.MonkeyPatch) -> Joins:
    """Counts callers that joined a parse in flight (``_claim`` returned ``(future, False)``)."""
    joined = Joins()
    real = cc._claim

    def spy(slot: cc.SlotKey, key: cc.FileKey) -> Any:
        claimed = real(slot, key)
        joined.note(claimed)
        return claimed

    monkeypatch.setattr(cc, "_claim", spy)
    return joined


class Outcomes:
    """Runs ``get`` on daemon threads (sync, or in a fresh event loop) and records each outcome."""

    def __init__(self, master: Path) -> None:
        self.master = master
        self.results: dict[str, Any] = {}
        self.threads: dict[str, threading.Thread] = {}

    def start(self, name: str) -> threading.Thread:
        return self._start(name, lambda: ContractCache().get("NFO", self.master))

    def start_async(self, name: str) -> threading.Thread:
        """``AsyncContractCache().get`` in ``asyncio.run`` on a thread of its own."""
        return self._start(name, lambda: asyncio.run(AsyncContractCache().get("NFO", self.master)))

    def _start(self, name: str, call: Callable[[], Any]) -> threading.Thread:
        def get() -> None:
            try:
                self.results[name] = call()
            except BaseException as exc:  # recorded for the asserts; keeps excepthook quiet
                self.results[name] = exc

        thread = threading.Thread(target=get, daemon=True)
        self.threads[name] = thread
        thread.start()
        return thread

    def join(self) -> None:
        for thread in self.threads.values():
            thread.join(JOIN_TIMEOUT)
        assert not [name for name, t in self.threads.items() if t.is_alive()], "a caller hangs"


class InterruptingLock:
    """A stand-in for ``_guard`` that raises ``KeyboardInterrupt`` in one armed thread.

    ``armed``: before the next acquire in that thread; ``armed_exit``: just after the next
    release in that thread (the lock is already free when the interrupt is raised).
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self.armed: int | None = None
        self.armed_exit: int | None = None

    def __enter__(self) -> InterruptingLock:
        if self.armed == threading.get_ident():
            self.armed = None
            raise KeyboardInterrupt
        self._lock.acquire()
        return self

    def __exit__(self, *exc: object) -> None:
        self._lock.release()
        if self.armed_exit == threading.get_ident():
            self.armed_exit = None
            raise KeyboardInterrupt


def run_threads(count: int, target: Callable[[], Any]) -> list[Any]:
    """Run ``target`` on ``count`` threads released together; each thread's result or error."""
    return run_each([target] * count)


def run_each(targets: list[Callable[[], Any]]) -> list[Any]:
    """Run each target on its own thread, all released together; each result or error."""
    count = len(targets)
    barrier = threading.Barrier(count)
    outcomes: list[Any] = [None] * count

    def worker(slot: int) -> None:
        barrier.wait(JOIN_TIMEOUT)
        try:
            outcomes[slot] = targets[slot]()
        except BaseException as exc:  # recorded for the asserts; keeps threading.excepthook quiet
            outcomes[slot] = exc

    threads = [threading.Thread(target=worker, args=(n,), daemon=True) for n in range(count)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(JOIN_TIMEOUT)
    assert not any(thread.is_alive() for thread in threads)
    return outcomes


def test_two_caches_share_one_index(master: Path, loads: Loads) -> None:
    first = ContractCache().get("NFO", master)
    second = ContractCache().get("NFO", master)

    assert first is second
    assert loads.count == 1
    assert len(cc._registry) == 1


def test_exchange_case_and_path_spelling_give_one_entry(
    tmp_path: Path, loads: Loads, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / "a").mkdir()
    master = write_master(tmp_path / "a" / "NFO_symbols.txt", ROWS)
    monkeypatch.chdir(tmp_path)
    relative = Path("a") / ".." / "a" / "NFO_symbols.txt"

    first = ContractCache().get("nfo ", relative)
    second = ContractCache().get("NFO", master)

    assert first is second
    assert loads.count == 1
    assert list(cc._registry) == [("NFO", str(master.resolve()))]


def test_other_folder_is_a_separate_entry(tmp_path: Path, loads: Loads) -> None:
    (tmp_path / "one").mkdir()
    (tmp_path / "two").mkdir()
    one = write_master(tmp_path / "one" / "NFO_symbols.txt", ROWS)
    two = write_master(tmp_path / "two" / "NFO_symbols.txt", ROWS)

    first = ContractCache().get("NFO", one)
    second = ContractCache().get("NFO", two)

    assert first is not second
    assert loads.count == 2
    assert len(cc._registry) == 2


def test_refreshed_file_is_parsed_once_and_replaces_the_entry(master: Path, loads: Loads) -> None:
    cache = ContractCache()
    old = cache.get("NFO", master)
    bump(master, [*ROWS, ADDED])

    new = cache.get("NFO", master)
    again = cache.get("NFO", master)

    assert loads.count == 2
    assert new is again and new is not old
    assert ADDED_SYMBOL in new.options and ADDED_SYMBOL not in old.options
    assert len(cc._registry) == 1
    entry = cc._registry[slot_key("NFO", master)].entry
    assert entry is not None and entry[0] == file_key(master) and stored(master) is new


def test_sync_threads_parse_once(master: Path, loads: Loads) -> None:
    loads.delay = 0.05

    outcomes = run_threads(16, lambda: ContractCache().get("NFO", master))

    assert all(isinstance(o, ContractIndex) for o in outcomes), outcomes
    assert len({id(o) for o in outcomes}) == 1
    assert loads.count == 1


def test_sync_waiters_retry_after_a_failed_parse(master: Path, loads: Loads) -> None:
    loads.delay = 0.05
    loads.fail_first = OSError("disk read failed")

    outcomes = run_threads(4, lambda: ContractCache().get("NFO", master))

    errors = [o for o in outcomes if isinstance(o, BaseException)]
    indexes = [o for o in outcomes if isinstance(o, ContractIndex)]
    assert len(errors) == 1 and isinstance(errors[0], OSError)  # the parse's owner
    assert len(indexes) == 3 and len({id(i) for i in indexes}) == 1
    assert loads.count <= 4
    parsed = loads.count

    assert ContractCache().get("NFO", master) is indexes[0]
    assert loads.count == parsed


def test_keyboard_interrupt_in_a_parse_frees_the_waiters(
    master: Path, loads: Loads, joins: Joins
) -> None:
    loads.hold_first = threading.Event()
    loads.fail_first = KeyboardInterrupt()
    callers = Outcomes(master)

    callers.start("owner")
    assert loads.started.wait(JOIN_TIMEOUT)  # the owner's parse is running and held
    callers.start("waiter")
    assert joins.wait(JOIN_TIMEOUT)  # the waiter joined the held parse
    loads.hold_first.set()
    callers.join()

    assert isinstance(callers.results["owner"], KeyboardInterrupt)  # only the owner sees it
    index = callers.results["waiter"]
    assert isinstance(index, ContractIndex)  # the waiter retried and parsed
    assert loads.count == 2
    assert not in_flight(master)
    assert ContractCache().get("NFO", master) is index
    assert loads.count == 2


def test_interrupt_while_storing_a_parse_frees_the_waiters(
    master: Path, loads: Loads, joins: Joins, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A ``KeyboardInterrupt`` while the owner waits for the lock to store its index."""
    guard = InterruptingLock()
    monkeypatch.setattr(cc, "_guard", guard)
    loads.hold_first = threading.Event()
    callers = Outcomes(master)

    owner = callers.start("owner")
    assert loads.started.wait(JOIN_TIMEOUT)
    callers.start("waiter")
    assert joins.wait(JOIN_TIMEOUT)
    guard.armed = owner.ident  # the owner's next lock: the one that stores its index
    loads.hold_first.set()
    callers.join()

    assert isinstance(callers.results["owner"], KeyboardInterrupt)
    assert isinstance(callers.results["waiter"], ContractIndex)
    assert loads.count == 1
    again = ContractCache().get("NFO", master)  # nothing was stored: parsed again, no hang
    assert loads.count == 2
    assert ContractCache().get("NFO", master) is again
    assert loads.count == 2


def test_interrupt_before_the_parse_starts_frees_the_waiters(
    master: Path, loads: Loads, joins: Joins, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A ``KeyboardInterrupt`` after the owner claimed the parse, before ``_run_parse`` runs."""
    real = cc._run_parse
    interrupted = threading.Event()

    def run_parse(*args: Any) -> None:
        if not interrupted.is_set():
            interrupted.set()
            assert joins.wait(JOIN_TIMEOUT)  # a waiter is on the parse
            raise KeyboardInterrupt
        real(*args)

    monkeypatch.setattr(cc, "_run_parse", run_parse)
    callers = Outcomes(master)

    callers.start("owner")
    callers.start("waiter")
    callers.join()

    owner, waiter = callers.results["owner"], callers.results["waiter"]
    if isinstance(owner, ContractIndex):  # the second thread claimed first
        owner, waiter = waiter, owner
    assert isinstance(owner, KeyboardInterrupt)
    assert isinstance(waiter, ContractIndex)
    assert loads.count == 1
    assert not in_flight(master)
    assert ContractCache().get("NFO", master) is waiter


def test_a_waiter_retries_under_the_files_current_key(
    master: Path, loads: Loads, joins: Joins
) -> None:
    """A failed parse is retried after a fresh stat: a refreshed file is parsed once, by its key."""
    loads.hold_first = threading.Event()
    loads.fail_first = OSError("disk read failed")
    callers = Outcomes(master)

    callers.start("owner")
    assert loads.started.wait(JOIN_TIMEOUT)
    callers.start("waiter")
    assert joins.wait(JOIN_TIMEOUT)
    bump(master, [*ROWS, ADDED])
    loads.hold_first.set()
    callers.join()

    assert isinstance(callers.results["owner"], OSError)
    index = callers.results["waiter"]
    assert isinstance(index, ContractIndex) and ADDED_SYMBOL in index.options
    entry = cc._registry[slot_key("NFO", master)].entry
    assert entry is not None and entry[0] == file_key(master)
    assert ContractCache().get("NFO", master) is index
    assert loads.count == 2


def test_a_vanished_file_reaches_a_retrying_waiter_as_file_not_found(
    master: Path, loads: Loads, joins: Joins
) -> None:
    loads.hold_first = threading.Event()
    loads.fail_first = OSError("disk read failed")
    callers = Outcomes(master)

    callers.start("owner")
    assert loads.started.wait(JOIN_TIMEOUT)
    callers.start("waiter")
    assert joins.wait(JOIN_TIMEOUT)
    master.unlink()
    loads.hold_first.set()
    callers.join()

    assert isinstance(callers.results["waiter"], FileNotFoundError)
    assert loads.count == 1  # the retry stopped at the stat


def test_the_parse_reads_the_file_its_key_was_taken_from(
    tmp_path: Path, loads: Loads, monkeypatch: pytest.MonkeyPatch
) -> None:
    """G6: a symlink re-pointed between the stat and the open does not change what is parsed."""
    (tmp_path / "old").mkdir()
    (tmp_path / "new").mkdir()
    old = write_master(tmp_path / "old" / "NFO_symbols.txt", ROWS)
    new = write_master(tmp_path / "new" / "NFO_symbols.txt", [*ROWS, ADDED])
    link = tmp_path / "NFO_symbols.txt"
    link.symlink_to(old)
    real = cc.file_key

    def file_key_then_swap(path: Path) -> cc.FileKey:
        key = real(path)
        if link.resolve() == old:
            link.unlink()
            link.symlink_to(new)
        return key

    monkeypatch.setattr(cc, "file_key", file_key_then_swap)

    index = ContractCache().get("NFO", link)

    assert ADDED_SYMBOL not in index.options  # the rows of the file that was stat'ed
    assert loads.count == 1


def test_index_under_a_newer_key_is_built_from_the_newer_file(master: Path, loads: Loads) -> None:
    loads.hold_first = threading.Event()
    outcomes: dict[str, Any] = {}

    def get_old() -> None:
        try:
            outcomes["a"] = ContractCache().get("NFO", master)
        except BaseException as exc:  # pragma: no cover - reported by the asserts
            outcomes["a"] = exc

    thread_a = threading.Thread(target=get_old)
    thread_a.start()
    assert loads.started.wait(JOIN_TIMEOUT)  # A read the old file and is held
    bump(master, [*ROWS, ADDED])

    index_b = ContractCache().get("NFO", master)  # B: the newer key, its own parse
    loads.hold_first.set()
    thread_a.join(JOIN_TIMEOUT)

    assert not thread_a.is_alive()
    index_a = outcomes["a"]
    assert isinstance(index_a, ContractIndex)
    assert ADDED_SYMBOL in index_b.options
    assert ADDED_SYMBOL not in index_a.options
    assert loads.count == 2
    entry = cc._registry[slot_key("NFO", master)].entry
    assert entry is not None
    assert entry[0] == file_key(master)
    assert stored(master) is index_b and ADDED_SYMBOL in index_b.options


def test_clear_empties_the_registry(master: Path, loads: Loads) -> None:
    ContractCache().get("NFO", master)
    assert cc._registry

    cc.clear()

    assert not cc._registry
    ContractCache().get("NFO", master)
    assert loads.count == 2


# --- async callers: tasks, several event loops, cancellation, failures ---------------------------


async def test_async_tasks_parse_once_off_the_loop(master: Path, loads: Loads) -> None:
    loads.delay = 0.05

    outcomes = await asyncio.gather(*(AsyncContractCache().get("NFO", master) for _ in range(32)))

    assert isinstance(outcomes[0], ContractIndex)
    assert len({id(o) for o in outcomes}) == 1
    assert loads.count == 1
    assert loads.threads and threading.get_ident() not in loads.threads  # not on the loop


async def test_sync_and_async_share_one_parse_in_progress(
    master: Path, loads: Loads, joins: Joins
) -> None:
    loads.hold_first = threading.Event()
    owner = asyncio.create_task(AsyncContractCache().get("NFO", master))
    assert await asyncio.to_thread(loads.started.wait, JOIN_TIMEOUT)  # the async parse is held
    callers = Outcomes(master)

    callers.start("sync")
    assert await asyncio.to_thread(joins.wait, JOIN_TIMEOUT)  # the thread joined it
    loads.hold_first.set()
    index = await asyncio.wait_for(owner, JOIN_TIMEOUT)
    await asyncio.to_thread(callers.join)

    assert callers.results["sync"] is index
    assert loads.count == 1


def test_two_event_loops_and_a_thread_parse_once(master: Path, loads: Loads) -> None:
    loads.delay = 0.05

    async def eight() -> list[ContractIndex]:
        return await asyncio.gather(*(AsyncContractCache().get("NFO", master) for _ in range(8)))

    def in_a_loop() -> list[ContractIndex]:
        return asyncio.run(eight())

    def in_a_thread() -> list[ContractIndex]:
        return [ContractCache().get("NFO", master)]

    outcomes = run_each([in_a_loop, in_a_loop, in_a_thread])

    assert not [o for o in outcomes if isinstance(o, BaseException)], outcomes
    indexes = [index for each in outcomes for index in each]
    assert len(indexes) == 17 and all(isinstance(i, ContractIndex) for i in indexes)
    assert len({id(i) for i in indexes}) == 1
    assert loads.count == 1


async def test_cancelled_waiter_does_not_cancel_the_parse(
    master: Path, loads: Loads, joins: Joins
) -> None:
    """A client's cancelled calls leave the parse running; the client keeps its result."""
    loads.hold_first = threading.Event()
    cache = AsyncContractCache()  # one client
    owner = asyncio.create_task(cache.get("NFO", master))
    assert await asyncio.to_thread(loads.started.wait, JOIN_TIMEOUT)
    joiner = asyncio.create_task(cache.get("NFO", master))
    assert await asyncio.to_thread(joins.wait, JOIN_TIMEOUT)

    owner.cancel()
    joiner.cancel()
    for task in (owner, joiner):
        with pytest.raises(asyncio.CancelledError):
            await task
    del owner, joiner, task
    loads.hold_first.set()
    assert await asyncio.to_thread(joins.owned[0].exception, JOIN_TIMEOUT) is None
    gc.collect()
    index = await asyncio.wait_for(cache.get("NFO", master), JOIN_TIMEOUT)

    assert loads.count == 1  # the cancelled callers' parse finished and was kept
    assert stored(master) is index
    assert await AsyncContractCache().get("NFO", master) is index
    assert loads.count == 1


async def test_failed_parse_reaches_every_async_waiter_and_is_retried(
    master: Path, loads: Loads, joins: Joins
) -> None:
    loads.hold_first = threading.Event()
    loads.fail_first = OSError("disk read failed")
    tasks = [asyncio.create_task(AsyncContractCache().get("NFO", master)) for _ in range(4)]
    assert await asyncio.to_thread(joins.wait, JOIN_TIMEOUT, 3)  # three joined the owner's parse

    loads.hold_first.set()
    outcomes = await asyncio.wait_for(asyncio.gather(*tasks, return_exceptions=True), JOIN_TIMEOUT)

    assert all(isinstance(o, OSError) for o in outcomes), outcomes
    assert len({id(o) for o in outcomes}) == 1  # the one parse's error, for every waiter
    assert loads.count == 1
    assert not in_flight(master)

    again = await AsyncContractCache().get("NFO", master)  # the next call retries
    assert isinstance(again, ContractIndex)
    assert loads.count == 2


def test_owner_loop_closing_does_not_strand_other_loops(
    master: Path, loads: Loads, joins: Joins
) -> None:
    """Loop A's parse runs on a thread of its own: A closes fully while loop B waits on it."""
    loads.hold_first = threading.Event()
    cancel_now = threading.Event()
    callers = Outcomes(master)

    async def owner_loop() -> str:
        task = asyncio.create_task(AsyncContractCache().get("NFO", master))
        assert await asyncio.to_thread(cancel_now.wait, JOIN_TIMEOUT)
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            return "cancelled"
        return "not cancelled"  # pragma: no cover - reported by the asserts

    thread_a = callers._start("a", lambda: asyncio.run(owner_loop()))
    assert loads.started.wait(JOIN_TIMEOUT)  # A's parse is running and held
    callers.start_async("b")
    assert joins.wait(JOIN_TIMEOUT)  # B waits on A's parse
    cancel_now.set()
    thread_a.join(JOIN_TIMEOUT)
    assert not thread_a.is_alive()  # loop A closed while its parse is still held
    assert callers.results["a"] == "cancelled"

    loads.hold_first.set()
    callers.join()

    index = callers.results["b"]
    assert isinstance(index, ContractIndex)
    assert loads.count == 1
    assert ContractCache().get("NFO", master) is index
    assert loads.count == 1


def test_async_joiner_retries_after_another_threads_keyboard_interrupt(
    master: Path, loads: Loads, joins: Joins
) -> None:
    """A sync owner's ``KeyboardInterrupt`` is never raised out of another thread's event loop."""
    loads.hold_first = threading.Event()
    loads.fail_first = KeyboardInterrupt()
    callers = Outcomes(master)

    callers.start("owner")
    assert loads.started.wait(JOIN_TIMEOUT)
    callers.start_async("waiter")
    assert joins.wait(JOIN_TIMEOUT)  # the async caller joined the sync owner's parse
    loads.hold_first.set()
    callers.join()

    assert isinstance(callers.results["owner"], KeyboardInterrupt)  # only the owner sees it
    index = callers.results["waiter"]
    assert isinstance(index, ContractIndex)  # the async waiter re-stat'ed and parsed
    assert loads.count == 2
    assert not in_flight(master)
    assert ContractCache().get("NFO", master) is index


def test_async_joiner_retries_after_an_abandoned_parse(
    master: Path, loads: Loads, joins: Joins, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The "interrupted" placeholder of a parse its owner never ran is not an async error."""
    real = cc._run_parse
    in_run_parse = threading.Event()

    def run_parse(*args: Any) -> None:
        if not in_run_parse.is_set():
            in_run_parse.set()
            assert joins.wait(JOIN_TIMEOUT)  # the async caller is on the parse
            raise KeyboardInterrupt
        real(*args)

    monkeypatch.setattr(cc, "_run_parse", run_parse)
    callers = Outcomes(master)

    callers.start("owner")
    assert in_run_parse.wait(JOIN_TIMEOUT)  # the sync owner claimed the parse
    callers.start_async("waiter")
    callers.join()

    assert isinstance(callers.results["owner"], KeyboardInterrupt)
    index = callers.results["waiter"]
    assert isinstance(index, ContractIndex)
    assert loads.count == 1
    assert not in_flight(master)
    assert ContractCache().get("NFO", master) is index


def test_async_owner_gets_its_own_keyboard_interrupt_and_nothing_is_left_unretrieved(
    master: Path, loads: Loads, caplog: pytest.LogCaptureFixture
) -> None:
    loads.fail_first = KeyboardInterrupt()
    callers = Outcomes(master)

    callers.start_async("owner")
    callers.join()
    gc.collect()

    assert isinstance(callers.results["owner"], KeyboardInterrupt)
    assert "never retrieved" not in caplog.text
    assert not in_flight(master)
    assert isinstance(ContractCache().get("NFO", master), ContractIndex)
    assert loads.count == 2


async def test_async_newer_file_during_a_parse(master: Path, loads: Loads) -> None:
    """G6: the caller that sees the newer file gets the newer rows; only they are stored."""
    loads.hold_first = threading.Event()
    task_a = asyncio.create_task(AsyncContractCache().get("NFO", master))
    assert await asyncio.to_thread(loads.started.wait, JOIN_TIMEOUT)  # A read the old file
    bump(master, [*ROWS, ADDED])

    index_b = await asyncio.wait_for(AsyncContractCache().get("NFO", master), JOIN_TIMEOUT)
    loads.hold_first.set()
    index_a = await asyncio.wait_for(task_a, JOIN_TIMEOUT)

    assert ADDED_SYMBOL in index_b.options
    assert ADDED_SYMBOL not in index_a.options
    assert loads.count == 2
    entry = cc._registry[slot_key("NFO", master)].entry
    assert entry is not None
    assert entry[0] == file_key(master)
    assert stored(master) is index_b
    assert await AsyncContractCache().get("NFO", master) is index_b


async def test_async_parse_reads_the_file_its_key_was_taken_from(
    tmp_path: Path, loads: Loads, monkeypatch: pytest.MonkeyPatch
) -> None:
    """G6: a symlink re-pointed between the stat and the open does not change what is parsed."""
    (tmp_path / "old").mkdir()
    (tmp_path / "new").mkdir()
    old = write_master(tmp_path / "old" / "NFO_symbols.txt", ROWS)
    new = write_master(tmp_path / "new" / "NFO_symbols.txt", [*ROWS, ADDED])
    link = tmp_path / "NFO_symbols.txt"
    link.symlink_to(old)
    real = cc.file_key

    def file_key_then_swap(path: Path) -> cc.FileKey:
        key = real(path)
        if link.resolve() == old:
            link.unlink()
            link.symlink_to(new)
        return key

    monkeypatch.setattr(cc, "file_key", file_key_then_swap)

    index = await AsyncContractCache().get("NFO", link)

    assert ADDED_SYMBOL not in index.options
    assert loads.count == 1


# --- an async caller's parse never waits for the loop's default executor (final review Imp 1) ---


def test_sync_callers_filling_the_default_executor_do_not_starve_an_async_parse(
    master: Path, loads: Loads, joins: Joins, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Both workers of a 2-worker default executor are sync calls joining an async-owned parse."""
    loads.hold_first = threading.Event()
    real_to_thread = asyncio.to_thread

    async def on_the_loop(func: Callable[..., Any], /, *args: Any) -> Any:
        return func(*args)

    def release_when_both_joined() -> None:
        if joins.wait(JOIN_TIMEOUT, 2):
            assert loads.hold_first is not None
            loads.hold_first.set()

    async def scenario() -> list[Any]:
        loop = asyncio.get_running_loop()
        loop.set_default_executor(concurrent.futures.ThreadPoolExecutor(max_workers=2))
        go = threading.Event()

        def sync_call() -> ContractIndex:
            assert go.wait(JOIN_TIMEOUT)
            return ContractCache().get("NFO", master)

        sync_calls = [loop.run_in_executor(None, sync_call) for _ in range(2)]  # both workers
        monkeypatch.setattr(asyncio, "to_thread", on_the_loop)  # the owner's stat cannot queue
        owner = asyncio.create_task(AsyncContractCache().get("NFO", master))
        await asyncio.sleep(0)  # one step of the owner: stat, claim, start its parse
        monkeypatch.setattr(asyncio, "to_thread", real_to_thread)
        assert len(joins.owned) == 1
        threading.Thread(target=release_when_both_joined, daemon=True).start()
        go.set()
        try:
            return await asyncio.wait_for(asyncio.gather(owner, *sync_calls), JOIN_TIMEOUT)
        finally:
            for future in joins.owned:  # a starved parse: free the stuck workers, then fail
                if not future.done():
                    future.set_exception(RuntimeError("the async-owned parse never ran"))

    outcomes = asyncio.run(scenario())

    assert all(isinstance(o, ContractIndex) for o in outcomes), outcomes
    assert len({id(o) for o in outcomes}) == 1
    assert loads.count == 1
    assert loads.names == ["tradesmart-contract-parse"]


async def test_a_parse_thread_that_cannot_start_frees_the_slot(
    master: Path, loads: Loads, joins: Joins, monkeypatch: pytest.MonkeyPatch
) -> None:
    refused = RuntimeError("can't start new thread")
    real_start = threading.Thread.start
    refusing = True

    def start(thread: threading.Thread) -> None:
        if refusing and thread.name == "tradesmart-contract-parse":
            raise refused
        real_start(thread)

    monkeypatch.setattr(threading.Thread, "start", start)

    with pytest.raises(RuntimeError) as caught:
        await asyncio.wait_for(AsyncContractCache().get("NFO", master), JOIN_TIMEOUT)

    assert caught.value is refused  # the owner gets the error
    (claimed,) = joins.owned
    assert isinstance(claimed.exception(), cc._Interrupted)  # its joiners retry
    state = cc._registry.get(slot_key("NFO", master))
    assert state is None or state.pending is None
    assert loads.count == 0
    refusing = False
    index = await asyncio.wait_for(AsyncContractCache().get("NFO", master), JOIN_TIMEOUT)
    assert isinstance(index, ContractIndex)
    assert loads.count == 1


# --- an interrupt between the async claim and the parse thread's start (parked minor) ---------


def test_an_interrupt_building_the_parse_thread_settles_the_claimed_parse(
    master: Path, loads: Loads, monkeypatch: pytest.MonkeyPatch
) -> None:
    real_init = threading.Thread.__init__

    def init(thread: threading.Thread, *args: Any, **kwargs: Any) -> None:
        if kwargs.get("name") == cc.PARSE_THREAD_NAME:
            raise KeyboardInterrupt
        real_init(thread, *args, **kwargs)

    monkeypatch.setattr(threading.Thread, "__init__", init)
    key, slot = file_key(master), slot_key("NFO", master)
    claimed = cc._claim(slot, key)
    assert isinstance(claimed, tuple)
    future, owner = claimed
    assert owner

    with pytest.raises(KeyboardInterrupt):
        cc._start_parse(slot, key, future)

    assert future.done()  # never left pending: its joiners retry
    assert isinstance(future.exception(), cc._Interrupted)
    assert not in_flight(master)
    assert loads.count == 0


def test_an_async_owner_interrupted_before_its_parse_starts_frees_a_waiting_joiner(
    master: Path, loads: Loads, joins: Joins, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A ``KeyboardInterrupt`` after the async claim, before the parse thread runs, hangs nobody."""

    def start_parse(*args: Any) -> None:
        assert joins.wait(JOIN_TIMEOUT)  # a sync caller is waiting on the claimed parse
        raise KeyboardInterrupt

    monkeypatch.setattr(cc, "_start_parse", start_parse)
    callers = Outcomes(master)

    callers.start_async("owner")
    assert _wait_until(lambda: in_flight(master))  # the async owner claimed the parse
    callers.start("waiter")
    callers.join()

    assert isinstance(callers.results["owner"], KeyboardInterrupt)  # the owner gets it
    index = callers.results["waiter"]
    assert isinstance(index, ContractIndex)  # the joiner retried and parsed on its own
    assert loads.count == 1
    assert not in_flight(master)


def _wait_until(check: Callable[[], bool]) -> bool:
    deadline = time.monotonic() + JOIN_TIMEOUT
    while not check():
        if time.monotonic() > deadline:
            return False
        time.sleep(0.005)
    return True


# --- an index lives while a client holds it (final review Imp 2) ------------------------------


def test_an_index_is_freed_when_the_last_cache_holding_it_is_gone(
    master: Path, loads: Loads
) -> None:
    first, second = ContractCache(), ContractCache()
    held = weakref.ref(first.get("NFO", master))
    assert second.get("NFO", master) is held()  # two live clients share one index
    assert loads.count == 1

    del first
    gc.collect()
    assert held() is not None  # the second client still holds it
    del second
    gc.collect()

    assert held() is None  # no client holds it: freed
    again = ContractCache().get("NFO", master)  # a new client parses again
    assert isinstance(again, ContractIndex)
    assert loads.count == 2


async def test_an_async_cache_keeps_its_index_until_it_is_gone(master: Path, loads: Loads) -> None:
    cache = AsyncContractCache()
    held = weakref.ref(await cache.get("NFO", master))
    gc.collect()
    assert held() is not None
    assert await AsyncContractCache().get("NFO", master) is held()
    assert loads.count == 1

    del cache
    gc.collect()

    assert held() is None


def test_a_refreshed_file_releases_the_clients_old_index(master: Path, loads: Loads) -> None:
    cache = ContractCache()
    old = weakref.ref(cache.get("NFO", master))
    bump(master, [*ROWS, ADDED])

    new = cache.get("NFO", master)
    gc.collect()

    assert old() is None  # the client's reference moved to the newer file's index
    assert ADDED_SYMBOL in new.options
    assert loads.count == 2


def test_a_freed_folders_slot_is_dropped_by_the_next_parse(tmp_path: Path, loads: Loads) -> None:
    (tmp_path / "one").mkdir()
    (tmp_path / "two").mkdir()
    one = write_master(tmp_path / "one" / "NFO_symbols.txt", ROWS)
    two = write_master(tmp_path / "two" / "NFO_symbols.txt", ROWS)
    ContractCache().get("NFO", one)  # nobody keeps the client: its index is freed
    gc.collect()

    cache = ContractCache()
    cache.get("NFO", two)

    assert list(cc._registry) == [slot_key("NFO", two)]  # the registry does not grow


# --- a forked child never waits on its parent's parse or lock (final review Imp 3) ------------

fork_only = pytest.mark.skipif(not hasattr(os, "fork"), reason="POSIX fork only")


def _fork(check: Callable[[], bool]) -> int:
    """Fork; the child exits 0 when ``check()`` is true, and is killed by an alarm if it hangs."""
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", DeprecationWarning)  # fork() of a multi-threaded process
        pid = os.fork()
    if pid == 0:  # pragma: no cover - the child: its coverage is not collected
        code = 1
        try:
            signal.alarm(int(JOIN_TIMEOUT))
            code = 0 if check() else 2
        finally:
            os._exit(code)
    return pid


def _child_exit_code(pid: int) -> int | str:
    _, status = os.waitpid(pid, 0)
    if os.WIFSIGNALED(status):
        return f"killed by signal {os.WTERMSIG(status)} (SIGALRM {int(signal.SIGALRM)}: hung)"
    return os.WEXITSTATUS(status)


@fork_only
def test_a_forked_child_parses_on_its_own_while_the_parent_parses(
    master: Path, loads: Loads
) -> None:
    loads.hold_first = threading.Event()
    callers = Outcomes(master)
    callers.start("parent")
    assert loads.started.wait(JOIN_TIMEOUT)  # the parent's parse is in flight
    try:
        pid = _fork(lambda: isinstance(ContractCache().get("NFO", master), ContractIndex))
        assert _child_exit_code(pid) == 0
    finally:
        loads.hold_first.set()
        callers.join()
    assert isinstance(callers.results["parent"], ContractIndex)


@fork_only
def test_a_forked_child_does_not_inherit_a_held_lock(master: Path, loads: Loads) -> None:
    with cc._guard:  # another thread of the parent holds the lock at the fork
        pid = _fork(lambda: isinstance(ContractCache().get("NFO", master), ContractIndex))
    assert _child_exit_code(pid) == 0


def test_after_fork_resets_the_lock_and_drops_parses_in_flight(
    master: Path, loads: Loads, monkeypatch: pytest.MonkeyPatch
) -> None:
    """What the child's at-fork hook does, run in this process (the child's coverage is lost)."""
    monkeypatch.setattr(cc, "_guard", cc._guard)  # restored after the test
    kept = ContractCache().get("NFO", master)
    (tmp := master.parent / "other").mkdir()
    other = write_master(tmp / "NFO_symbols.txt", ROWS)
    claimed = cc._claim(slot_key("NFO", other), file_key(other))  # a parse in flight
    assert isinstance(claimed, tuple) and claimed[1]
    old_guard = cc._guard
    old_guard.acquire()  # held by a thread that does not exist in the child
    try:
        cc._after_fork()
    finally:
        old_guard.release()

    assert cc._guard is not old_guard and not cc._guard.locked()
    assert slot_key("NFO", other) not in cc._registry  # the parse in flight is dropped
    assert ContractCache().get("NFO", master) is kept  # finished entries stay valid
    assert loads.count == 1


# --- an interrupt right as the claim releases the lock (final review Minor 4) ------------------


def test_interrupt_as_the_claim_releases_the_lock_frees_the_slot(
    master: Path, loads: Loads, monkeypatch: pytest.MonkeyPatch
) -> None:
    guard = InterruptingLock()
    monkeypatch.setattr(cc, "_guard", guard)
    guard.armed_exit = threading.get_ident()  # the claim's release: the parse is already claimed

    with pytest.raises(KeyboardInterrupt):
        ContractCache().get("NFO", master)

    state = cc._registry.get(slot_key("NFO", master))
    assert state is None or state.pending is None or state.pending[1].done()
    callers = Outcomes(master)
    callers.start("next")
    callers.join()  # no caller waits on a parse nobody runs
    assert isinstance(callers.results["next"], ContractIndex)
    assert loads.count == 1
