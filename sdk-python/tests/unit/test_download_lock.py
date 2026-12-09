"""The process-wide registry of script-master downloads (``tradesmart._download_lock``).

The module state and its rules (event numbers, the settle checks of the spec's call flow step 3,
the error copies), then the coordinators ``run_async`` and ``run_sync`` driven by stub plans and
downloads. No network. The autouse ``_download_registry`` fixture in ``tests/conftest.py``
empties the registry before and after each test.
"""

from __future__ import annotations

import asyncio
import contextlib
import gc
import logging
import os
import signal
import threading
import time
import warnings
import weakref
from collections.abc import Callable, Coroutine
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from tradesmart import _download_lock as dl
from tradesmart._download_lock import SlotKey
from tradesmart.errors import ConfigurationError, NetworkError, ServerError, TradeSmartError

BASE_URL = "https://example.invalid/scripmaster"
CHILD_TIMEOUT = 5


@pytest.fixture
def key(tmp_path: Path) -> SlotKey:
    return dl.slot_key("NSE", BASE_URL, tmp_path / "NSE_symbols.txt")


def _succeed(key: SlotKey, *, forced: bool = False, kind: dl.Kind = "full") -> int:
    """Record one successful download that starts now; its start number."""
    started = dl.begin()
    dl.record(key, started=started, forced=forced, kind=kind, error=None, closed=False)
    return started


def _fail(
    key: SlotKey, error: BaseException, *, kind: dl.Kind = "full", closed: bool = False
) -> None:
    started = dl.begin()
    dl.record(key, started=started, forced=False, kind=kind, error=error, closed=closed)


# --- successes --------------------------------------------------------------------------------


def test_success_after_arrival_settles_non_forced_only(key: SlotKey) -> None:
    since = dl.arrival()
    _succeed(key)
    assert dl.settled(key, since=since, force=False, kind="full") is True
    assert dl.settled(key, since=since, force=True, kind="full") is False


def test_success_before_arrival_does_not_settle(key: SlotKey) -> None:
    _succeed(key)
    since = dl.arrival()
    assert dl.settled(key, since=since, force=False, kind="conditional") is False


def test_unknown_slot_is_not_settled(key: SlotKey) -> None:
    assert dl.settled(key, since=dl.arrival(), force=False, kind="full") is False


def test_forced_success_settles_forced_callers_that_arrived_before_its_start(
    key: SlotKey,
) -> None:
    started = dl.begin()
    since = dl.arrival()  # arrives after the forced download started
    dl.record(key, started=started, forced=True, kind="full", error=None, closed=False)
    assert dl.settled(key, since=since, force=True, kind="full") is False

    since = dl.arrival()
    _succeed(key, forced=True)  # starts after this arrival
    assert dl.settled(key, since=since, force=True, kind="full") is True


def test_forced_start_keeps_the_larger_value(key: SlotKey) -> None:
    for _ in range(5):
        dl.begin()  # event numbers 1..5
    assert dl.arrival() == 5
    dl.record(key, started=5, forced=True, kind="full", error=None, closed=False)
    dl.record(key, started=3, forced=True, kind="full", error=None, closed=False)
    assert dl.settled(key, since=4, force=True, kind="full") is True


def test_settled_logs_the_file_name_only(key: SlotKey, caplog: pytest.LogCaptureFixture) -> None:
    since = dl.arrival()
    _succeed(key)
    with caplog.at_level(logging.DEBUG, logger="tradesmart"):
        assert dl.settled(key, since=since, force=False, kind="full")
    assert "script master NSE_symbols.txt already downloaded by another caller" in caplog.text
    assert str(Path(key[2]).parent) not in caplog.text


# --- failures ---------------------------------------------------------------------------------


def test_two_failures_of_the_same_kind_raise_the_later_copy(
    key: SlotKey, caplog: pytest.LogCaptureFixture
) -> None:
    since = dl.arrival()
    _fail(key, NetworkError("a"))
    later = NetworkError("b")
    later.add_note("from the downloading client")
    try:
        raise later from ValueError("the httpx cause")
    except NetworkError as caught:
        _fail(key, caught)

    raised: list[BaseException] = []
    for _ in range(2):
        with (
            caplog.at_level(logging.DEBUG, logger="tradesmart"),
            pytest.raises(NetworkError) as info,
        ):
            dl.settled(key, since=since, force=False, kind="full")
        raised.append(info.value)
    for error in raised:
        assert type(error) is NetworkError
        assert str(error) == "b"
        assert error is not later
        assert error.__cause__ is None
        assert error.__suppress_context__ is True
        assert not hasattr(error, "__notes__")
    assert raised[0] is not raised[1]
    assert (
        "raising the error of the last two failed script-master downloads of NSE_symbols.txt"
        in caplog.text
    )
    assert dl.settled(key, since=since, force=False, kind="conditional") is False


def test_a_forced_caller_is_stopped_by_two_failures_of_its_kind(key: SlotKey) -> None:
    since = dl.arrival()
    _fail(key, NetworkError("a"))
    _fail(key, NetworkError("b"))
    with pytest.raises(NetworkError, match="^b$"):
        dl.settled(key, since=since, force=True, kind="full")


def test_one_failure_does_not_raise(key: SlotKey) -> None:
    since = dl.arrival()
    _fail(key, NetworkError("a"))
    assert dl.settled(key, since=since, force=False, kind="full") is False


def test_failures_before_arrival_are_ignored(key: SlotKey) -> None:
    _fail(key, NetworkError("a"))
    since = dl.arrival()
    _fail(key, NetworkError("b"))
    assert dl.settled(key, since=since, force=False, kind="full") is False


def test_only_the_last_two_failures_are_kept(key: SlotKey) -> None:
    _fail(key, NetworkError("a"))
    since = dl.arrival()
    _fail(key, NetworkError("b"))
    _fail(key, NetworkError("c"))
    with pytest.raises(NetworkError, match="^c$"):
        dl.settled(key, since=since, force=False, kind="full")


def test_success_clears_failures(key: SlotKey) -> None:
    """Only a forced caller sees it: a non-forced success does not settle it, failures may."""
    since = dl.arrival()
    _fail(key, NetworkError("a"))
    _succeed(key)  # non-forced: clears the failure before it
    _fail(key, NetworkError("b"))
    assert dl.settled(key, since=since, force=True, kind="full") is False  # one failure left


def test_closed_client_failure_is_not_counted(key: SlotKey) -> None:
    since = dl.arrival()
    _fail(key, NetworkError("a"), closed=True)
    _fail(key, NetworkError("b"), closed=True)
    assert dl.settled(key, since=since, force=False, kind="full") is False


@pytest.mark.parametrize(
    "interrupt", [KeyboardInterrupt, SystemExit, asyncio.CancelledError], ids=lambda t: t.__name__
)
def test_interrupt_is_not_counted(key: SlotKey, interrupt: type[BaseException]) -> None:
    since = dl.arrival()
    _fail(key, interrupt())
    _fail(key, interrupt())
    assert dl.settled(key, since=since, force=False, kind="full") is False


def test_failures_are_kept_per_slot(key: SlotKey, tmp_path: Path) -> None:
    other = dl.slot_key("NFO", BASE_URL, tmp_path / "NFO_symbols.txt")
    since = dl.arrival()
    _fail(key, NetworkError("a"))
    _fail(other, NetworkError("b"))
    assert dl.settled(key, since=since, force=False, kind="full") is False
    assert dl.settled(other, since=since, force=False, kind="full") is False


# --- error copies -----------------------------------------------------------------------------


def test_api_error_copy_keeps_fields() -> None:
    error = ServerError(
        "script_master: HTTP 503", endpoint="script_master", http_status=503, raw="x"
    )
    copy = dl.copy_error(error)
    assert type(copy) is ServerError
    assert copy is not error
    assert str(copy) == "script_master: HTTP 503"
    assert copy.args == error.args
    assert isinstance(copy, ServerError)
    assert copy.message == "script_master: HTTP 503"
    assert copy.endpoint == "script_master"
    assert copy.http_status == 503
    assert copy.raw == "x"


def test_snapshot_drops_cause_traceback_and_notes() -> None:
    try:
        try:
            raise ValueError("inner")
        except ValueError as inner:
            raise NetworkError("script_master: network error (ConnectError)") from inner
    except NetworkError as caught:
        caught.add_note("a note")
        snap = dl.snapshot(caught)
    assert type(snap) is NetworkError
    assert str(snap) == "script_master: network error (ConnectError)"
    assert snap.__cause__ is None
    assert snap.__context__ is None
    assert snap.__traceback__ is None
    assert not hasattr(snap, "__notes__")


def test_non_sdk_error_becomes_trade_smart_error() -> None:
    snap = dl.snapshot(PermissionError(13, "denied", "/x/NSE_symbols.txt"))
    assert type(snap) is TradeSmartError
    assert str(snap) == "script_master: download failed (PermissionError)"


# --- slot keys --------------------------------------------------------------------------------


def test_slot_key_resolves_spellings(tmp_path: Path) -> None:
    folder = tmp_path / "dir"
    folder.mkdir()
    plain = dl.slot_key("NSE", BASE_URL, folder / "NSE_symbols.txt")
    detour = dl.slot_key("NSE", BASE_URL, tmp_path / "dir" / ".." / "dir" / "NSE_symbols.txt")
    assert plain == detour
    assert plain == ("NSE", BASE_URL, str((folder / "NSE_symbols.txt").resolve()))
    assert dl.slot_key("NSE", "https://other.invalid/files", folder / "NSE_symbols.txt") != plain


# --- event numbers, waiting, clear and fork ---------------------------------------------------


def test_event_numbers_increase() -> None:
    first = dl.arrival()
    started = dl.begin()
    assert started == first + 1
    assert dl.arrival() == started
    assert dl.begin() == started + 1


def test_waiting_starts_at_zero() -> None:
    assert dl.waiting() == 0


def test_clear_empties_the_registry(key: SlotKey, monkeypatch: pytest.MonkeyPatch) -> None:
    since = dl.arrival()
    _succeed(key)
    monkeypatch.setattr(dl, "_waiting", 3)
    dl.clear()
    assert dl.waiting() == 0
    assert dl.settled(key, since=since, force=False, kind="full") is False


def test_fork_hook_clears_the_registry(key: SlotKey, monkeypatch: pytest.MonkeyPatch) -> None:
    """What the child's at-fork hook does, run in this process (the child's coverage is lost)."""
    monkeypatch.setattr(dl, "_guard", dl._guard)  # restored after the test
    since = dl.arrival()
    _succeed(key)
    monkeypatch.setattr(dl, "_waiting", 2)
    old_guard = dl._guard
    old_guard.acquire()  # held by a thread that does not exist in the child
    try:
        dl._reset_after_fork()
        assert dl._guard is not old_guard
        assert dl.waiting() == 0
        assert dl.settled(key, since=since, force=False, kind="full") is False
        assert dl.arrival() == 0
    finally:
        old_guard.release()


fork_only = pytest.mark.skipif(not hasattr(os, "fork"), reason="POSIX fork only")


def _fork(check: Callable[[], bool]) -> int:
    """Fork; the child exits 0 when ``check()`` is true, and is killed by an alarm if it hangs."""
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", DeprecationWarning)  # fork() of a multi-threaded process
        pid = os.fork()
    if pid == 0:  # pragma: no cover - the child: its coverage is not collected
        code = 1
        try:
            signal.alarm(CHILD_TIMEOUT)
            code = 0 if check() else 2
        finally:
            os._exit(code)
    return pid


@fork_only
def test_a_forked_child_does_not_inherit_a_held_lock_or_the_registry(key: SlotKey) -> None:
    since = dl.arrival()
    _succeed(key)
    with dl._guard:  # another thread of the parent holds the lock at the fork
        pid = _fork(lambda: not dl.settled(key, since=since, force=False, kind="full"))
    _, status = os.waitpid(pid, 0)
    assert os.WIFEXITED(status), f"child killed by signal {os.WTERMSIG(status)} (hung)"
    assert os.WEXITSTATUS(status) == 0


# --- coordinators: run_async and run_sync with stub plans -------------------------------------
#
# The stubs stand in for ``Instruments.download``: ``replan`` is the re-plan with a fresh
# ``now`` (``None`` once the file is fresh, like ``_plan``) and ``fetch`` the download, held on
# a gate until the test has every caller where it wants it.

NOW = datetime(2026, 12, 9, 10, 0, tzinfo=UTC)
FULL: dl.Plan = ({}, NOW)
CONDITIONAL: dl.Plan = ({"If-Modified-Since": "Wed, 09 Dec 2026 01:25:00 GMT"}, NOW)
BOUND = 5.0  # every wait for a condition is bounded


def _never_closed() -> bool:
    return False


async def _until(check: Callable[[], object], timeout: float = BOUND) -> None:
    async with asyncio.timeout(timeout):
        while not check():
            await asyncio.sleep(0.01)


def _wait_until(check: Callable[[], object], timeout: float = BOUND) -> None:
    deadline = time.monotonic() + timeout
    while not check():
        assert time.monotonic() < deadline, "condition not reached in time"
        time.sleep(0.01)


class AsyncStub:
    """``replan`` / ``fetch`` for ``run_async``; ``fetch`` waits for ``gate``."""

    def __init__(
        self, target: Path, *, fresh_after_success: bool = True, hold: bool = True
    ) -> None:
        self.target = target
        self.fresh_after_success = fresh_after_success
        self.gate = asyncio.Event()
        if not hold:
            self.gate.set()
        self.replan_gate = asyncio.Event()
        self.replan_gate.set()
        self.replanning = 0
        self.fetched: list[dl.Plan] = []
        self.errors: list[BaseException] = []
        self.delay = 0.0
        self.succeeded = False

    def run(
        self,
        key: SlotKey,
        *,
        force: bool = False,
        plan: dl.Plan = FULL,
        is_closed: Callable[[], bool] = _never_closed,
    ) -> Coroutine[Any, Any, Path]:
        """One caller; it arrives now (``since`` is read when this is called)."""

        async def replan() -> dl.Plan | None:
            self.replanning += 1
            await self.replan_gate.wait()
            return None if self.succeeded and self.fresh_after_success else plan

        return dl.run_async(
            key,
            since=dl.arrival(),
            force=force,
            kind=dl.kind_of(plan),
            target=self.target,
            is_closed=is_closed,
            replan=replan,
            fetch=self.fetch,
        )

    async def fetch(self, plan: dl.Plan) -> Path:
        self.fetched.append(plan)
        await self.gate.wait()
        if self.delay:
            await asyncio.sleep(self.delay)
        if self.errors:
            raise self.errors.pop(0)
        self.succeeded = True
        return self.target


def _idle() -> None:
    """Nothing running and nobody waiting."""
    assert dl.waiting() == 0
    assert dl._running == {}
    assert dl._tasks == set()


def test_kind_of_a_plan() -> None:
    assert dl.kind_of(FULL) == "full"
    assert dl.kind_of(CONDITIONAL) == "conditional"


async def test_async_waiters_share_one_fetch(key: SlotKey) -> None:
    stub = AsyncStub(Path(key[2]))
    callers = [asyncio.create_task(stub.run(key)) for _ in range(50)]
    await _until(lambda: dl.waiting() == 49 and stub.fetched)
    stub.gate.set()
    results = await asyncio.wait_for(asyncio.gather(*callers), BOUND)
    assert results == [stub.target] * 50
    assert stub.fetched == [FULL]
    _idle()


async def test_all_waiters_wake_in_one_pass_on_a_busy_loop(key: SlotKey) -> None:
    stub = AsyncStub(Path(key[2]))
    stop = False

    async def busy() -> None:
        while not stop:
            await asyncio.sleep(0)

    spinners = [asyncio.create_task(busy()) for _ in range(1000)]
    try:
        callers = [asyncio.create_task(stub.run(key)) for _ in range(5000)]
        await _until(lambda: dl.waiting() == 4999 and stub.fetched, timeout=30)
        started = time.monotonic()
        stub.gate.set()
        results = await asyncio.wait_for(asyncio.gather(*callers), 30)
        elapsed = time.monotonic() - started
    finally:
        stop = True
        await asyncio.gather(*spinners)
    assert results == [stub.target] * 5000
    assert len(stub.fetched) == 1
    assert elapsed < 3.0, f"5,000 waiters took {elapsed:.2f} s to wake and return"


async def test_cancelled_downloader_keeps_the_download(key: SlotKey) -> None:
    stub = AsyncStub(Path(key[2]))
    first = asyncio.create_task(stub.run(key))
    await _until(lambda: stub.fetched)
    waiters = [asyncio.create_task(stub.run(key)) for _ in range(5)]
    await _until(lambda: dl.waiting() == 5)
    first.cancel()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(first, BOUND)  # at once: the download is still held
    assert len(dl._tasks) == 1  # the download goes on without its caller
    stub.gate.set()
    assert await asyncio.wait_for(asyncio.gather(*waiters), BOUND) == [stub.target] * 5
    assert len(stub.fetched) == 1
    _idle()


async def test_twenty_timeouts_one_fetch(key: SlotKey) -> None:
    stub = AsyncStub(Path(key[2]), hold=False)
    stub.delay = 0.3
    for _ in range(20):  # one after another, each cut long before the download ends
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(stub.run(key), 0.05)
    await _until(lambda: not dl._tasks)
    assert len(stub.fetched) == 1
    _idle()


async def test_cancel_during_replan_sends_nothing(key: SlotKey) -> None:
    stub = AsyncStub(Path(key[2]), hold=False)
    stub.replan_gate.clear()
    first = asyncio.create_task(stub.run(key))
    await _until(lambda: stub.replanning)
    first.cancel()
    with pytest.raises(asyncio.CancelledError):
        await first
    assert stub.fetched == []
    _idle()  # the wait ended
    stub.replan_gate.set()
    assert await asyncio.wait_for(stub.run(key), BOUND) == stub.target
    assert len(stub.fetched) == 1


async def test_cancelled_waiter_leaves_the_download_untouched(key: SlotKey) -> None:
    stub = AsyncStub(Path(key[2]))
    first = asyncio.create_task(stub.run(key))
    await _until(lambda: stub.fetched)
    waiter = asyncio.create_task(stub.run(key))
    await _until(lambda: dl.waiting() == 1)
    waiter.cancel()
    with pytest.raises(asyncio.CancelledError):
        await waiter
    (download,) = dl._tasks
    assert not download.done()
    assert dl.waiting() == 0
    stub.gate.set()
    assert await asyncio.wait_for(first, BOUND) == stub.target
    assert len(stub.fetched) == 1
    _idle()


async def test_guard_failed_background_download_logs_nothing(
    key: SlotKey, caplog: pytest.LogCaptureFixture
) -> None:
    """A guard of the promise to the exit service, not a test of the done callback alone: once
    the caller is cancelled, ``asyncio.shield`` also reads the download's exception, so this
    passes even without the callback's ``task.exception()``. It fails if a later change drops
    both (for example awaiting the task without ``shield``)."""
    caplog.set_level(logging.DEBUG)
    stub = AsyncStub(Path(key[2]))
    stub.errors.append(NetworkError("script_master: network error (ConnectError)"))
    first = asyncio.create_task(stub.run(key))
    await _until(lambda: stub.fetched)
    first.cancel()
    with pytest.raises(asyncio.CancelledError):
        await first
    del first
    stub.gate.set()
    await _until(lambda: not dl._tasks)
    gc.collect()
    await asyncio.sleep(0)
    assert "never retrieved" not in caplog.text
    _idle()


async def test_replan_finding_the_file_fresh_answers_every_waiter_in_one_pass(
    key: SlotKey,
) -> None:
    """Another writer (another process, another server's slot, this slot on another loop)
    made the file fresh between the waiters' plans and the downloader's re-plan: one re-plan,
    every waiter answered at once (recorded as a success), not one re-plan per waiter in turn."""
    stub = AsyncStub(Path(key[2]))
    stub.replan_gate.clear()
    callers = [asyncio.create_task(stub.run(key)) for _ in range(2000)]
    await _until(lambda: dl.waiting() == 1999 and stub.replanning)
    stub.succeeded = True  # the re-plan now finds the file fresh
    started = time.monotonic()
    stub.replan_gate.set()
    results = await asyncio.wait_for(asyncio.gather(*callers), 30)
    elapsed = time.monotonic() - started
    assert results == [stub.target] * 2000
    assert stub.replanning == 1
    assert stub.fetched == []
    assert elapsed < 3.0, f"2,000 waiters took {elapsed:.2f} s"
    _idle()


async def test_replan_error_ends_the_wait(key: SlotKey) -> None:
    stub = AsyncStub(Path(key[2]), hold=False)
    stub.replan_gate.clear()

    async def broken() -> dl.Plan | None:
        await stub.replan_gate.wait()
        raise OSError("disk gone")

    first = asyncio.create_task(
        dl.run_async(
            key,
            since=dl.arrival(),
            force=False,
            kind="full",
            target=stub.target,
            is_closed=_never_closed,
            replan=broken,
            fetch=stub.fetch,
        )
    )
    await _until(lambda: dl._running)
    waiter = asyncio.create_task(stub.run(key))
    await _until(lambda: dl.waiting() == 1)
    stub.replan_gate.set()
    with pytest.raises(OSError, match="disk gone"):
        await asyncio.wait_for(first, BOUND)
    assert await asyncio.wait_for(waiter, BOUND) == stub.target  # its own turn: it fetches
    assert len(stub.fetched) == 1
    _idle()


async def test_a_failed_download_wakes_the_next_waiter_to_try(key: SlotKey) -> None:
    stub = AsyncStub(Path(key[2]))
    stub.errors.append(NetworkError("blip"))
    first = asyncio.create_task(stub.run(key))
    await _until(lambda: stub.fetched)
    waiters = [asyncio.create_task(stub.run(key)) for _ in range(5)]
    await _until(lambda: dl.waiting() == 5)
    stub.gate.set()
    with pytest.raises(NetworkError, match="^blip$"):
        await asyncio.wait_for(first, BOUND)
    assert await asyncio.wait_for(asyncio.gather(*waiters), BOUND) == [stub.target] * 5
    assert len(stub.fetched) == 2
    _idle()


async def test_two_failed_downloads_raise_for_the_remaining_waiters(key: SlotKey) -> None:
    stub = AsyncStub(Path(key[2]))
    stub.errors.extend([NetworkError("a"), NetworkError("b")])
    first = asyncio.create_task(stub.run(key))
    await _until(lambda: stub.fetched)
    waiters = [asyncio.create_task(stub.run(key)) for _ in range(5)]
    await _until(lambda: dl.waiting() == 5)
    stub.gate.set()
    outcomes = await asyncio.wait_for(
        asyncio.gather(first, *waiters, return_exceptions=True), BOUND
    )
    assert [str(error) for error in outcomes] == ["a", "b", "b", "b", "b", "b"]
    assert all(type(error) is NetworkError for error in outcomes)
    assert len({id(error) for error in outcomes}) == 6
    assert len(stub.fetched) == 2
    _idle()


async def test_records_the_kind_of_the_plan_fetched(key: SlotKey) -> None:
    """A conditional caller whose re-plan finds the file gone downloads, and fails, as full;
    the failure also counts for its own kind (conditional): the file is gone for its kind too."""
    since = dl.arrival()
    stub = AsyncStub(Path(key[2]), hold=False)

    async def replan() -> dl.Plan:
        return FULL

    for _ in range(2):
        stub.errors.append(NetworkError("down"))
        with pytest.raises(NetworkError):
            await dl.run_async(
                key,
                since=dl.arrival(),
                force=False,
                kind="conditional",
                target=stub.target,
                is_closed=_never_closed,
                replan=replan,
                fetch=stub.fetch,
            )
    with pytest.raises(NetworkError):
        dl.settled(key, since=since, force=False, kind="conditional")
    with pytest.raises(NetworkError):
        dl.settled(key, since=since, force=False, kind="full")


async def test_failures_of_full_callers_do_not_stop_conditional_callers(key: SlotKey) -> None:
    """A full caller's full failures stay full only: conditional callers are not stopped."""
    since = dl.arrival()
    stub = AsyncStub(Path(key[2]), hold=False)
    stub.errors.extend([NetworkError("a"), NetworkError("b")])
    for _ in range(2):
        with pytest.raises(NetworkError):
            await stub.run(key)
    assert dl.settled(key, since=since, force=False, kind="conditional") is False


async def test_conditional_waiters_stop_after_two_failures_whose_re_plan_turned_full(
    key: SlotKey,
) -> None:
    """Stale-file callers (conditional) wait; the file is deleted and the server is down: each
    downloader's re-plan is full, and its failure counts for the waiters' kind too, so after
    two failures the remaining waiters raise instead of downloading one after another."""
    stub = AsyncStub(Path(key[2]))
    stub.errors.extend(NetworkError(f"down {n}") for n in range(6))

    async def replan() -> dl.Plan:
        return FULL  # the file is gone

    def call() -> Coroutine[Any, Any, Path]:
        return dl.run_async(
            key,
            since=dl.arrival(),
            force=False,
            kind="conditional",
            target=stub.target,
            is_closed=_never_closed,
            replan=replan,
            fetch=stub.fetch,
        )

    first = asyncio.create_task(call())
    await _until(lambda: stub.fetched)
    waiters = [asyncio.create_task(call()) for _ in range(5)]
    await _until(lambda: dl.waiting() == 5)
    stub.gate.set()
    outcomes = await asyncio.wait_for(
        asyncio.gather(first, *waiters, return_exceptions=True), BOUND
    )
    assert all(type(error) is NetworkError for error in outcomes)
    assert [str(error) for error in outcomes] == ["down 0"] + ["down 1"] * 5
    assert stub.fetched == [FULL, FULL]
    _idle()


async def test_closed_client_sends_nothing(key: SlotKey) -> None:
    stub = AsyncStub(Path(key[2]), hold=False)
    with pytest.raises(ConfigurationError, match="client is closed"):
        await stub.run(key, is_closed=lambda: True)
    assert stub.fetched == []
    assert stub.replanning == 0
    _idle()


async def test_closed_while_waiting_takes_its_turn_after_a_failure(key: SlotKey) -> None:
    stub = AsyncStub(Path(key[2]))
    stub.errors.append(NetworkError("down"))
    first = asyncio.create_task(stub.run(key))
    await _until(lambda: stub.fetched)
    closed = asyncio.create_task(stub.run(key, is_closed=lambda: True))
    await _until(lambda: dl.waiting() == 1)
    stub.gate.set()
    with pytest.raises(NetworkError):
        await asyncio.wait_for(first, BOUND)
    with pytest.raises(ConfigurationError, match="client is closed"):
        await asyncio.wait_for(closed, BOUND)
    assert len(stub.fetched) == 1
    _idle()


async def test_closed_while_waiting_gets_the_file_after_a_success(key: SlotKey) -> None:
    stub = AsyncStub(Path(key[2]))
    first = asyncio.create_task(stub.run(key))
    await _until(lambda: stub.fetched)
    closed = asyncio.create_task(stub.run(key, is_closed=lambda: True))
    await _until(lambda: dl.waiting() == 1)
    stub.gate.set()
    assert await asyncio.wait_for(first, BOUND) == stub.target
    assert await asyncio.wait_for(closed, BOUND) == stub.target
    _idle()


async def test_closed_during_the_download_is_not_counted(key: SlotKey) -> None:
    since = dl.arrival()
    stub = AsyncStub(Path(key[2]), hold=False)
    stub.errors.extend([NetworkError("a"), NetworkError("b")])
    for _ in range(2):
        with pytest.raises(NetworkError):
            await stub.run(key, is_closed=iter([False, True]).__next__)
    assert dl.settled(key, since=since, force=False, kind="full") is False


def test_asyncio_run_ending_mid_download_releases(
    key: SlotKey, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    since = dl.arrival()

    async def job() -> None:
        stub = AsyncStub(Path(key[2]))
        callers = [asyncio.create_task(stub.run(key)) for _ in range(3)]
        await _until(lambda: dl.waiting() == 2 and stub.fetched)
        assert callers  # still running: asyncio.run cancels them and the download

    asyncio.run(job())
    gc.collect()
    _idle()
    assert "never retrieved" not in caplog.text
    assert "destroyed" not in caplog.text
    assert dl.settled(key, since=since, force=False, kind="full") is False  # nothing recorded


def test_ten_runs_keep_no_loops(key: SlotKey) -> None:
    loops: list[weakref.ref[asyncio.AbstractEventLoop]] = []

    async def job() -> None:
        loops.append(weakref.ref(asyncio.get_running_loop()))
        stub = AsyncStub(Path(key[2]))
        callers = [asyncio.create_task(stub.run(key)) for _ in range(5)]
        await _until(lambda: dl.waiting() == 4 and stub.fetched)
        stub.gate.set()
        assert await asyncio.gather(*callers) == [stub.target] * 5

    for _ in range(10):
        asyncio.run(job())
    gc.collect()
    _idle()
    assert all(ref() is None for ref in loops)


# --- forced calls (D2) ------------------------------------------------------------------------


async def test_forced_burst_one_fetch(key: SlotKey) -> None:
    stub = AsyncStub(Path(key[2]), fresh_after_success=False)
    calls = [stub.run(key, force=True) for _ in range(50)]  # all arrive before any starts
    callers = [asyncio.create_task(call) for call in calls]
    await _until(lambda: dl.waiting() == 49 and stub.fetched)
    stub.gate.set()
    assert await asyncio.wait_for(asyncio.gather(*callers), BOUND) == [stub.target] * 50
    assert len(stub.fetched) == 1
    _idle()


async def test_forced_during_older_forced_two_fetches(key: SlotKey) -> None:
    stub = AsyncStub(Path(key[2]), fresh_after_success=False)
    first = asyncio.create_task(stub.run(key, force=True))
    await _until(lambda: stub.fetched)
    later = [asyncio.create_task(stub.run(key, force=True)) for _ in range(50)]
    await _until(lambda: dl.waiting() == 50)
    stub.gate.set()
    assert await asyncio.wait_for(asyncio.gather(first, *later), BOUND) == [stub.target] * 51
    assert len(stub.fetched) == 2
    _idle()


async def test_forced_waits_for_conditional_then_fetches(key: SlotKey) -> None:
    stub = AsyncStub(Path(key[2]), fresh_after_success=False)
    recheck = asyncio.create_task(stub.run(key, plan=CONDITIONAL))
    await _until(lambda: stub.fetched)
    forced = asyncio.create_task(stub.run(key, force=True))
    await _until(lambda: dl.waiting() == 1)
    assert stub.fetched == [CONDITIONAL]  # the forced call waits
    stub.gate.set()
    assert await asyncio.wait_for(asyncio.gather(recheck, forced), BOUND) == [stub.target] * 2
    assert stub.fetched == [CONDITIONAL, FULL]
    _idle()


async def test_non_forced_after_forced_success_no_fetch(key: SlotKey) -> None:
    stub = AsyncStub(Path(key[2]), fresh_after_success=False)
    forced = asyncio.create_task(stub.run(key, force=True))
    await _until(lambda: stub.fetched)
    normal = asyncio.create_task(stub.run(key, plan=CONDITIONAL))
    await _until(lambda: dl.waiting() == 1)
    stub.gate.set()
    assert await asyncio.wait_for(asyncio.gather(forced, normal), BOUND) == [stub.target] * 2
    assert stub.fetched == [FULL]
    _idle()


# --- run_sync ---------------------------------------------------------------------------------


class SyncStub:
    """``replan`` / ``fetch`` for ``run_sync``; ``fetch`` waits for ``gate``."""

    def __init__(self, target: Path, *, hold: bool = True) -> None:
        self.target = target
        self.gate = threading.Event()
        if not hold:
            self.gate.set()
        self.fetched: list[dl.Plan] = []
        self.errors: list[BaseException] = []
        self._lock = threading.Lock()

    def run(self, key: SlotKey, *, is_closed: Callable[[], bool] = _never_closed) -> Path:
        return dl.run_sync(
            key,
            since=dl.arrival(),
            force=False,
            kind="full",
            target=self.target,
            is_closed=is_closed,
            replan=lambda: FULL,
            fetch=self.fetch,
        )

    def fetch(self, plan: dl.Plan) -> Path:
        with self._lock:
            self.fetched.append(plan)
        assert self.gate.wait(BOUND)
        with self._lock:
            if self.errors:
                raise self.errors.pop(0)
        return self.target


def _sync_lock_held(key: SlotKey) -> bool:
    with dl._guard:
        return dl._slot(key).thread_lock.locked()


def test_sync_threads_share_one_fetch(key: SlotKey) -> None:
    stub = SyncStub(Path(key[2]))
    with ThreadPoolExecutor(16) as pool:
        futures = [pool.submit(stub.run, key) for _ in range(16)]
        _wait_until(lambda: dl.waiting() == 15 and stub.fetched)
        stub.gate.set()
        results = [future.result(BOUND) for future in futures]
    assert results == [stub.target] * 16
    assert len(stub.fetched) == 1
    assert dl.waiting() == 0
    assert not _sync_lock_held(key)


def test_sync_failure_is_recorded_and_raised_unchanged(key: SlotKey) -> None:
    since = dl.arrival()
    stub = SyncStub(Path(key[2]), hold=False)
    errors = [NetworkError("a"), NetworkError("b")]
    stub.errors.extend(errors)
    for error in errors:
        with pytest.raises(NetworkError) as info:
            stub.run(key)
        assert info.value is error
    with pytest.raises(NetworkError, match="^b$"):
        dl.settled(key, since=since, force=False, kind="full")


def test_sync_conditional_waiters_stop_after_two_failures_whose_re_plan_turned_full(
    key: SlotKey,
) -> None:
    """As the async test: conditional waiting threads, the file gone (re-plan full), the server
    down; two full failures also count as conditional, so the rest raise with no fetch."""
    stub = SyncStub(Path(key[2]))
    stub.errors.extend(NetworkError(f"down {n}") for n in range(6))

    def call() -> Path:
        return dl.run_sync(
            key,
            since=dl.arrival(),
            force=False,
            kind="conditional",
            target=stub.target,
            is_closed=_never_closed,
            replan=lambda: FULL,  # the file is gone
            fetch=stub.fetch,
        )

    with ThreadPoolExecutor(6) as pool:
        first = pool.submit(call)
        _wait_until(lambda: stub.fetched)
        waiters = [pool.submit(call) for _ in range(5)]
        _wait_until(lambda: dl.waiting() == 5)
        stub.gate.set()
        outcomes = [future.exception(BOUND) for future in [first, *waiters]]
    assert all(type(error) is NetworkError for error in outcomes)
    assert [str(error) for error in outcomes] == ["down 0"] + ["down 1"] * 5
    assert stub.fetched == [FULL, FULL]
    assert dl.waiting() == 0
    assert not _sync_lock_held(key)


def test_keyboard_interrupt_releases_the_sync_lock(key: SlotKey) -> None:
    since = dl.arrival()
    stub = SyncStub(Path(key[2]), hold=False)
    stub.errors.extend([KeyboardInterrupt(), KeyboardInterrupt()])
    for _ in range(2):
        with pytest.raises(KeyboardInterrupt):
            stub.run(key)
    assert not _sync_lock_held(key)
    assert dl.settled(key, since=since, force=False, kind="full") is False  # not recorded
    assert stub.run(key) == stub.target
    assert len(stub.fetched) == 3


def test_sync_closed_client_sends_nothing(key: SlotKey) -> None:
    stub = SyncStub(Path(key[2]), hold=False)
    with pytest.raises(ConfigurationError, match="client is closed"):
        stub.run(key, is_closed=lambda: True)
    assert stub.fetched == []
    assert not _sync_lock_held(key)


def test_sync_waiter_returns_after_another_threads_success(key: SlotKey) -> None:
    stub = SyncStub(Path(key[2]))
    with ThreadPoolExecutor(2) as pool:
        first = pool.submit(stub.run, key)
        _wait_until(lambda: stub.fetched)
        second = pool.submit(stub.run, key)
        _wait_until(lambda: dl.waiting() == 1)
        stub.gate.set()
        assert first.result(BOUND) == second.result(BOUND) == stub.target
    assert len(stub.fetched) == 1


def test_sync_caller_answered_before_it_waits_does_not_take_the_lock(key: SlotKey) -> None:
    stub = SyncStub(Path(key[2]), hold=False)
    since = dl.arrival()
    _succeed(key)  # another thread's download finished after this caller arrived
    with dl._guard:
        lock = dl._slot(key).thread_lock
    with lock:  # held: the caller would block if it tried to take it
        assert (
            dl.run_sync(
                key,
                since=since,
                force=False,
                kind="full",
                target=stub.target,
                is_closed=_never_closed,
                replan=lambda: FULL,
                fetch=stub.fetch,
            )
            == stub.target
        )
    assert stub.fetched == []


def test_sync_replan_finding_the_file_fresh_answers_every_waiter(key: SlotKey) -> None:
    """As the async test: one re-plan finds the file fresh; the waiting threads take the lock
    in turn but are answered by the recorded success, with no re-plan of their own."""
    stub = SyncStub(Path(key[2]), hold=False)
    gate = threading.Event()
    replans: list[int] = []

    def replan() -> dl.Plan | None:
        replans.append(threading.get_ident())
        assert gate.wait(BOUND)
        return None

    def call() -> Path:
        return dl.run_sync(
            key,
            since=dl.arrival(),
            force=False,
            kind="full",
            target=stub.target,
            is_closed=_never_closed,
            replan=replan,
            fetch=stub.fetch,
        )

    with ThreadPoolExecutor(4) as pool:
        futures = [pool.submit(call) for _ in range(4)]
        try:
            _wait_until(lambda: dl.waiting() == 3 and replans)
        finally:
            gate.set()
        results = [future.result(BOUND) for future in futures]
    assert results == [stub.target] * 4
    assert len(replans) == 1
    assert stub.fetched == []


def test_sync_replan_finding_the_file_fresh_sends_nothing(key: SlotKey) -> None:
    stub = SyncStub(Path(key[2]), hold=False)
    path = dl.run_sync(
        key,
        since=dl.arrival(),
        force=False,
        kind="conditional",
        target=stub.target,
        is_closed=_never_closed,
        replan=lambda: None,
        fetch=stub.fetch,
    )
    assert path == stub.target
    assert stub.fetched == []
    assert not _sync_lock_held(key)


class _InterruptedLock:
    """A thread lock whose wait is interrupted (Ctrl+C while a caller waits)."""

    released = False

    def acquire(self, timeout: float = -1) -> bool:
        raise KeyboardInterrupt

    def release(self) -> None:  # pragma: no cover - must not be called
        self.released = True


def test_interrupt_while_waiting_for_the_sync_lock(key: SlotKey) -> None:
    stub = SyncStub(Path(key[2]), hold=False)
    lock = _InterruptedLock()
    with dl._guard:
        dl._slot(key).thread_lock = lock  # type: ignore[assignment]
    with pytest.raises(KeyboardInterrupt):
        stub.run(key)
    assert dl.waiting() == 0
    assert lock.released is False
    assert stub.fetched == []


def test_clear_forgets_running_downloads(key: SlotKey) -> None:
    loop = asyncio.new_event_loop()
    try:
        future: asyncio.Future[None] = loop.create_future()
        dl._running[(key, loop)] = future
        dl.clear()
        assert dl._running == {}
        assert dl._tasks == set()
    finally:
        loop.close()
