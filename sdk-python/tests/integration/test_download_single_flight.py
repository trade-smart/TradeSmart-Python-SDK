"""One script-master download per burst (Design 2): real clients, GETs counted and held.

Every client is a real ``AsyncTradeSmart`` or ``TradeSmart`` on an ``httpx.MockTransport``. The
mocked server counts the script-master GETs and holds each one until the test has every caller
waiting (``_download_lock.waiting()``), then answers. The autouse ``_download_registry`` fixture
(``tests/conftest.py``) empties the process-wide registry around each test.
"""

from __future__ import annotations

import asyncio
import contextvars
import inspect
import logging
import threading
import time
from collections.abc import AsyncIterator, Awaitable, Callable, Coroutine
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from pathlib import Path
from typing import Any

import httpx
import pytest

import tradesmart.instruments as instruments
from tests.integration.test_instruments import SAMPLE, make_zip
from tests.integration.test_option_contract_cache import Parses
from tests.integration.test_script_master_freshness import Clock, past, written
from tests.integration.test_shared_contract_cache import _complete, _nifty_future, _order
from tradesmart import (
    AsyncTradeSmart,
    ClientConfig,
    ConfigurationError,
    NetworkError,
    NotFoundError,
    RequestTimeoutError,
    ServerError,
    TradeSmart,
    TradeSmartError,
)
from tradesmart import _download_lock as dl
from tradesmart.testing import OfflineBroker
from tradesmart.testing._rest import AsyncOfflineTransport

CLIENTS = 50
BOUND = 10.0  # every wait is bounded
UAT_BASE = "https://uat.example.invalid/files"

Reply = Callable[[httpx.Request], httpx.Response | Awaitable[httpx.Response]]


# --- the mocked script-master server ----------------------------------------------------------


def _code(request: httpx.Request) -> str:
    return request.url.path.rsplit("/", 1)[-1].split("_", 1)[0]


def ok(request: httpx.Request) -> httpx.Response:
    """The zipped script master of the requested exchange (no ``Last-Modified``)."""
    code = _code(request)
    return httpx.Response(200, content=make_zip((f"{code}_symbols.txt", SAMPLE)))


def not_modified(request: httpx.Request) -> httpx.Response:
    return httpx.Response(304)


def fails(failure: Callable[[], Exception] | int) -> Reply:
    """A reply that raises a fresh ``failure()`` or answers HTTP ``failure``."""

    def reply(request: httpx.Request) -> httpx.Response:
        if isinstance(failure, int):
            return httpx.Response(failure, text="script master unavailable")
        raise failure()

    return reply


FAILURES = [
    pytest.param(lambda: httpx.ConnectError("down"), NetworkError, True, id="connect-error"),
    pytest.param(lambda: httpx.ReadTimeout("slow"), RequestTimeoutError, True, id="read-timeout"),
    pytest.param(503, ServerError, False, id="503"),
    pytest.param(404, NotFoundError, False, id="404"),
]


class Server:
    """Answers each script-master GET with the next reply (the last one repeats), after
    ``gate`` is set (only GETs for which ``held`` is true wait for it)."""

    def __init__(
        self, *replies: Reply, held: Callable[[httpx.Request], bool] = lambda request: True
    ) -> None:
        self.replies = list(replies)
        self.held = held
        self.gate = asyncio.Event()
        self.requests: list[httpx.Request] = []

    async def handle(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if self.held(request):
            await self.gate.wait()
        reply = self.replies.pop(0) if len(self.replies) > 1 else self.replies[0]
        result = reply(request)
        if inspect.isawaitable(result):
            return await result
        return result


@pytest.fixture
async def make() -> AsyncIterator[Callable[..., AsyncTradeSmart]]:
    """Builds ``AsyncTradeSmart`` clients on a ``Server``; closes them and their httpx clients."""
    built: list[tuple[AsyncTradeSmart, httpx.AsyncClient]] = []

    def build(server: Server, **config: Any) -> AsyncTradeSmart:
        http = httpx.AsyncClient(transport=httpx.MockTransport(server.handle))
        client = AsyncTradeSmart(
            "TEST123", access_token="t", config=ClientConfig(**config), http_client=http
        )
        built.append((client, http))
        return client

    yield build
    for client, http in built:
        await client.aclose()
        await http.aclose()


async def _until(check: Callable[[], object], timeout: float = BOUND) -> None:
    async with asyncio.timeout(timeout):
        while not check():
            await asyncio.sleep(0.01)


def _wait_until(check: Callable[[], object], timeout: float = BOUND) -> None:
    deadline = time.monotonic() + timeout
    while not check():
        assert time.monotonic() < deadline, "condition not reached in time"
        time.sleep(0.01)


async def _burst(
    server: Server, calls: list[Coroutine[Any, Any, Path]], *, gets: int = 1
) -> list[Any]:
    """Start every call, wait until ``gets`` new GETs are held and every other caller waits,
    then let the server answer; each call's path or error."""
    sent = len(server.requests)
    tasks = [asyncio.create_task(call) for call in calls]
    await _until(lambda: len(server.requests) - sent == gets and dl.waiting() == len(calls) - gets)
    server.gate.set()
    return await asyncio.wait_for(asyncio.gather(*tasks, return_exceptions=True), BOUND)


def _cache_warnings(caplog: pytest.LogCaptureFixture) -> list[str]:
    return [
        r.getMessage()
        for r in caplog.records
        if r.levelno == logging.WARNING and "cached script master" in r.getMessage()
    ]


class Spy:
    """Records the first argument (a path) of each call of a module function, then calls it."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, name: str) -> None:
        self.paths: list[Path] = []
        real = getattr(instruments, name)

        def spy(*args: Any, **kwargs: Any) -> Any:
            self.paths.append(args[0])
            return real(*args, **kwargs)

        monkeypatch.setattr(instruments, name, spy)


# --- one GET per burst ------------------------------------------------------------------------


async def test_cold_folder_fifty_async_clients_one_get(tmp_path: Path, make: Any) -> None:
    server = Server(ok)
    clients = [make(server) for _ in range(CLIENTS)]
    results = await _burst(server, [c.download_instruments("NSE", tmp_path) for c in clients])
    path = tmp_path / "NSE_symbols.txt"
    assert results == [path] * CLIENTS
    assert len(server.requests) == 1
    assert path.read_text(encoding="utf-8") == SAMPLE
    assert dl.waiting() == 0


@pytest.fixture
def parses(monkeypatch: pytest.MonkeyPatch) -> Parses:
    """Counts the script-master parses of the process-wide contract cache."""
    counter = Parses()
    monkeypatch.setattr(instruments, "load", counter.wrap(instruments.load))
    return counter


async def test_fifty_first_sliced_orders_one_get_one_parse(
    monkeypatch: pytest.MonkeyPatch, parses: Parses
) -> None:
    gate = asyncio.Event()
    gets: list[httpx.Request] = []
    real = AsyncOfflineTransport.handle_async_request

    async def held(self: AsyncOfflineTransport, request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("_symbols.txt.zip"):
            gets.append(request)
            await gate.wait()
        return await real(self, request)

    monkeypatch.setattr(AsyncOfflineTransport, "handle_async_request", held)
    with OfflineBroker() as broker:
        _nifty_future(broker)  # also deletes any cached NFO file: a cold folder
        clients = [broker.async_client() for _ in range(CLIENTS)]
        try:
            tasks = [asyncio.create_task(c.place_sliced_order(**_order())) for c in clients]
            await _until(lambda: len(gets) == 1 and dl.waiting() == CLIENTS - 1)
            gate.set()
            results = await asyncio.wait_for(asyncio.gather(*tasks), 60)
        finally:
            for client in clients:
                await client.aclose()
        for result in results:
            _complete(result)
        assert len(broker.orders) == 3 * CLIENTS
    assert len(gets) == 1
    assert parses.count == 1


@pytest.mark.parametrize("reply", [not_modified, ok], ids=["304", "200"])
async def test_stale_file_fifty_clients_one_conditional_get(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, make: Any, reply: Reply
) -> None:
    path = written(tmp_path / "NSE_symbols.txt", past(6, 55))  # older than the 07:00 refresh
    Clock(monkeypatch, past(10, 0))
    writes = Spy(monkeypatch, "_write_atomic")
    checks = Spy(monkeypatch, "_mark_checked")
    server = Server(reply)
    clients = [make(server) for _ in range(CLIENTS)]
    results = await _burst(server, [c.download_instruments("NSE", tmp_path) for c in clients])
    assert results == [path] * CLIENTS
    assert len(server.requests) == 1
    assert "If-Modified-Since" in server.requests[0].headers
    assert writes.paths.count(path) == (1 if reply is ok else 0)  # the file
    assert checks.paths == [path]  # and its .checked sidecar, once


async def test_exchange_letter_case_shares_one_slot(tmp_path: Path, make: Any) -> None:
    server = Server(ok)
    lower, upper = make(server), make(server)
    results = await _burst(
        server,
        [lower.download_instruments("nse", tmp_path), upper.download_instruments("NSE", tmp_path)],
    )
    assert results == [tmp_path / "NSE_symbols.txt"] * 2
    assert len(server.requests) == 1


async def test_two_exchanges_never_wait_for_each_other(tmp_path: Path, make: Any) -> None:
    server = Server(ok, held=lambda request: _code(request) == "NSE")
    nse_client, nfo_client = make(server), make(server)
    nse = asyncio.create_task(nse_client.download_instruments("NSE", tmp_path))
    await _until(lambda: server.requests)
    nfo = await asyncio.wait_for(nfo_client.download_instruments("NFO", tmp_path), BOUND)
    assert nfo == tmp_path / "NFO_symbols.txt"
    assert not nse.done()  # the NSE GET is still held
    server.gate.set()
    assert await asyncio.wait_for(nse, BOUND) == tmp_path / "NSE_symbols.txt"
    assert sorted(_code(request) for request in server.requests) == ["NFO", "NSE"]


async def test_two_servers_one_folder_both_download(tmp_path: Path, make: Any) -> None:
    server = Server(ok)
    production = make(server)
    uat = make(server, script_master_base_url=UAT_BASE)
    results = await _burst(
        server,
        [
            production.download_instruments("NSE", tmp_path),
            uat.download_instruments("NSE", tmp_path),
        ],
        gets=2,  # both GETs are in flight at once: neither waits for the other
    )
    assert results == [tmp_path / "NSE_symbols.txt"] * 2
    assert sorted(request.url.host for request in server.requests) == [
        "uat.example.invalid",
        "v2api.tradesmartonline.in",
    ]


async def test_different_folders_one_get_each(tmp_path: Path, make: Any) -> None:
    server = Server(ok)
    first, second = tmp_path / "a", tmp_path / "b"
    calls = [make(server).download_instruments("NSE", folder) for folder in (first, second) * 5]
    results = await _burst(server, calls, gets=2)
    assert results == [first / "NSE_symbols.txt", second / "NSE_symbols.txt"] * 5
    assert len(server.requests) == 2


async def test_one_folder_two_spellings_one_get(tmp_path: Path, make: Any) -> None:
    folder = tmp_path / "dir"
    folder.mkdir()
    detour = tmp_path / "dir" / ".." / "dir"
    server = Server(ok)
    results = await _burst(
        server,
        [
            make(server).download_instruments("NSE", folder),
            make(server).download_instruments("NSE", detour),
        ],
    )
    assert results == [folder / "NSE_symbols.txt", detour / "NSE_symbols.txt"]
    assert len(server.requests) == 1


async def test_file_deleted_after_a_shared_download_is_downloaded_again(
    tmp_path: Path, make: Any
) -> None:
    server = Server(ok)
    clients = [make(server) for _ in range(10)]
    path = tmp_path / "NSE_symbols.txt"
    assert (
        await _burst(server, [c.download_instruments("NSE", tmp_path) for c in clients])
        == [path] * 10
    )
    path.unlink()  # a cleanup job
    server.gate = asyncio.Event()
    assert (
        await _burst(server, [c.download_instruments("NSE", tmp_path) for c in clients])
        == [path] * 10
    )
    assert len(server.requests) == 2
    assert "If-Modified-Since" not in server.requests[1].headers  # a full download
    assert path.read_text(encoding="utf-8") == SAMPLE


# --- event loops and threads ------------------------------------------------------------------


def _sync_server(gate: threading.Event | None = None) -> tuple[list[httpx.Request], Reply]:
    hits: list[httpx.Request] = []
    lock = threading.Lock()

    def handle(request: httpx.Request) -> httpx.Response:
        with lock:
            hits.append(request)
        if gate is not None:
            assert gate.wait(BOUND)
        return ok(request)

    return hits, handle


def _async_client(handler: Reply) -> AsyncTradeSmart:
    return AsyncTradeSmart(
        "TEST123",
        access_token="t",
        http_client=httpx.AsyncClient(transport=httpx.MockTransport(handler)),
    )


async def _download_all(clients: list[AsyncTradeSmart], folder: Path) -> list[Path]:
    try:
        return await asyncio.gather(*(c.download_instruments("NSE", folder) for c in clients))
    finally:
        for client in clients:
            await client.aclose()


def test_two_event_loops_at_most_two_gets(tmp_path: Path) -> None:
    gate = threading.Event()
    hits, handle = _sync_server()

    async def held(request: httpx.Request) -> httpx.Response:
        hits.append(request)
        async with asyncio.timeout(BOUND):
            while not gate.is_set():
                await asyncio.sleep(0.01)
        return ok(request)

    def loop_job() -> list[Path]:
        return asyncio.run(_download_all([_async_client(held) for _ in range(10)], tmp_path))

    with ThreadPoolExecutor(2) as pool:
        futures = [pool.submit(loop_job) for _ in range(2)]
        try:
            _wait_until(lambda: len(hits) == 2 and dl.waiting() == 18)
        finally:
            gate.set()  # never leave a loop thread spinning
        results = [future.result(BOUND) for future in futures]
    assert results == [[tmp_path / "NSE_symbols.txt"] * 10] * 2
    assert len(hits) == 2  # one per event loop


def test_a_loop_whose_turn_comes_after_another_loops_success_sends_none(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Loop B's callers arrive (and find the file missing) before loop A downloads it."""
    hold: contextvars.ContextVar[threading.Event | None] = contextvars.ContextVar(
        "hold", default=None
    )
    planned = threading.Semaphore(0)
    real_plan = instruments._InstrumentsBase._plan

    def plan(self: Any, target: Path, force: bool, now: datetime) -> dict[str, str] | None:
        result = real_plan(self, target, force, now)
        event = hold.get()
        if event is not None and not event.is_set():
            planned.release()
            assert event.wait(BOUND)
        return result

    monkeypatch.setattr(instruments._InstrumentsBase, "_plan", plan)
    hits, handle = _sync_server()
    release = threading.Event()

    def loop_b() -> list[Path]:
        hold.set(release)
        return asyncio.run(_download_all([_async_client(handle) for _ in range(5)], tmp_path))

    with ThreadPoolExecutor(1) as pool:
        later = pool.submit(loop_b)
        try:
            for _ in range(5):
                assert planned.acquire(timeout=BOUND)  # every caller of loop B planned a download
            first = asyncio.run(_download_all([_async_client(handle) for _ in range(5)], tmp_path))
            assert len(hits) == 1
        finally:
            release.set()
        assert later.result(BOUND) == first == [tmp_path / "NSE_symbols.txt"] * 5
    assert len(hits) == 1


def test_sixteen_sync_threads_one_get(tmp_path: Path) -> None:
    gate = threading.Event()
    hits, handle = _sync_server(gate)
    clients = [
        TradeSmart(
            "TEST123",
            access_token="t",
            http_client=httpx.Client(transport=httpx.MockTransport(handle)),
        )
        for _ in range(16)
    ]
    try:
        with ThreadPoolExecutor(16) as pool:
            futures = [pool.submit(c.download_instruments, "NSE", tmp_path) for c in clients]
            try:
                _wait_until(lambda: len(hits) == 1 and dl.waiting() == 15)
            finally:
                gate.set()
            results = [future.result(BOUND) for future in futures]
    finally:
        for client in clients:
            client.close()
    assert results == [tmp_path / "NSE_symbols.txt"] * 16
    assert len(hits) == 1


# --- failures ---------------------------------------------------------------------------------


@pytest.mark.parametrize(("failure", "error", "chained"), FAILURES)
async def test_one_failed_get_then_the_next_caller_downloads(
    tmp_path: Path, make: Any, failure: Any, error: type[Exception], chained: bool
) -> None:
    server = Server(fails(failure), ok)
    clients = [make(server) for _ in range(10)]
    results = await _burst(server, [c.download_instruments("NSE", tmp_path) for c in clients])
    raised = [r for r in results if isinstance(r, BaseException)]
    assert len(raised) == 1
    assert type(raised[0]) is error
    assert results.count(tmp_path / "NSE_symbols.txt") == 9
    assert len(server.requests) == 2


@pytest.mark.parametrize(("failure", "error", "chained"), FAILURES)
async def test_two_failed_gets_every_caller_raises(
    tmp_path: Path, make: Any, failure: Any, error: type[Exception], chained: bool
) -> None:
    server = Server(fails(failure))
    clients = [make(server) for _ in range(10)]
    results = await _burst(server, [c.download_instruments("NSE", tmp_path) for c in clients])
    assert all(type(r) is error for r in results)
    assert len({str(r) for r in results}) == 1
    assert len({id(r) for r in results}) == 10
    # C2: the two downloaders raise their own errors; the waiters' copies carry nothing of theirs
    own = [r for r in results if r.__traceback__ is not None and r.__cause__ is not None]
    assert len(own) == (2 if chained else 0)
    waiters = [r for r in results if r.__cause__ is None]
    assert len(waiters) == (8 if chained else 10)
    assert all(not hasattr(r, "__notes__") for r in results)
    assert len(server.requests) == 2


async def test_stale_file_with_a_failed_recheck_all_get_the_cached_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, make: Any, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.WARNING, logger="tradesmart")
    path = written(tmp_path / "NSE_symbols.txt", past(6, 55))
    Clock(monkeypatch, past(10, 0))
    server = Server(fails(lambda: httpx.ConnectError("down")))
    clients = [make(server) for _ in range(CLIENTS)]
    results = await _burst(server, [c.download_instruments("NSE", tmp_path) for c in clients])
    assert results == [path] * CLIENTS
    assert len(server.requests) == 1
    assert _cache_warnings(caplog) == [
        "using the cached script master; re-check failed: NetworkError"
    ]


async def test_failed_forced_downloads_do_not_fail_stale_file_callers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, make: Any, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.WARNING, logger="tradesmart")
    path = written(tmp_path / "NSE_symbols.txt", past(6, 55))
    Clock(monkeypatch, past(10, 0))
    server = Server(fails(lambda: httpx.ConnectError("down")))
    clients = [make(server) for _ in range(7)]
    first = asyncio.create_task(clients[0].download_instruments("NSE", tmp_path, force=True))
    await _until(lambda: server.requests)
    second = asyncio.create_task(clients[1].download_instruments("NSE", tmp_path, force=True))
    await _until(lambda: dl.waiting() == 1)
    stale = [asyncio.create_task(c.download_instruments("NSE", tmp_path)) for c in clients[2:]]
    await _until(lambda: dl.waiting() == 6)
    server.gate.set()
    forced = await asyncio.wait_for(asyncio.gather(first, second, return_exceptions=True), BOUND)
    assert [type(r) for r in forced] == [NetworkError, NetworkError]
    assert await asyncio.wait_for(asyncio.gather(*stale), BOUND) == [path] * 5
    assert len(server.requests) == 3
    assert "If-Modified-Since" not in server.requests[1].headers
    assert "If-Modified-Since" in server.requests[2].headers  # the stale callers' own re-check
    assert _cache_warnings(caplog) == [
        "using the cached script master; re-check failed: NetworkError"
    ]


async def test_unwritable_folder_waiters_raise_a_trade_smart_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, make: Any
) -> None:
    def denied(target: Path, data: bytes) -> Path:
        raise PermissionError(13, "Permission denied", str(target))

    monkeypatch.setattr(instruments, "_write_atomic", denied)
    server = Server(ok)
    clients = [make(server) for _ in range(10)]
    results = await _burst(server, [c.download_instruments("NSE", tmp_path) for c in clients])
    own = [r for r in results if isinstance(r, PermissionError)]
    assert len(own) == 2  # the two downloaders raise their own OSError, as today
    assert all(r.filename == str(tmp_path / "NSE_symbols.txt") for r in own)
    waiters = [r for r in results if not isinstance(r, PermissionError)]
    assert len(waiters) == 8
    for error in waiters:
        assert type(error) is TradeSmartError
        assert str(error) == "script_master: download failed (PermissionError)"
        assert error.__cause__ is None
    assert len(server.requests) == 2


async def test_fifty_waiters_of_two_capped_downloads_raise_in_about_twice_the_cap(
    tmp_path: Path, make: Any
) -> None:
    server = Server(ok)  # the gate is never set: every GET outlasts the cap
    clients = [make(server, script_master_timeout=0.2) for _ in range(CLIENTS)]
    started = time.monotonic()
    results = await asyncio.wait_for(
        asyncio.gather(
            *(c.download_instruments("NSE", tmp_path) for c in clients), return_exceptions=True
        ),
        BOUND,
    )
    elapsed = time.monotonic() - started
    assert all(type(r) is RequestTimeoutError for r in results)
    assert len(server.requests) == 2
    assert elapsed < 2.0, f"took {elapsed:.2f} s with a 0.2 s cap"


# --- closed clients and cancellation ----------------------------------------------------------


async def test_client_closed_while_waiting_raises_closed_after_a_failure(
    tmp_path: Path, make: Any
) -> None:
    server = Server(fails(lambda: httpx.ConnectError("down")))
    downloader, waiter = make(server), make(server)
    first = asyncio.create_task(downloader.download_instruments("NSE", tmp_path))
    await _until(lambda: server.requests)
    second = asyncio.create_task(waiter.download_instruments("NSE", tmp_path))
    await _until(lambda: dl.waiting() == 1)
    await waiter.aclose()
    server.gate.set()
    with pytest.raises(NetworkError):
        await asyncio.wait_for(first, BOUND)
    with pytest.raises(ConfigurationError, match="client is closed"):
        await asyncio.wait_for(second, BOUND)
    assert len(server.requests) == 1  # nothing sent for the closed client


async def test_client_closed_while_waiting_gets_the_file_after_a_success(
    tmp_path: Path, make: Any
) -> None:
    server = Server(ok)
    downloader, waiter = make(server), make(server)
    first = asyncio.create_task(downloader.download_instruments("NSE", tmp_path))
    await _until(lambda: server.requests)
    second = asyncio.create_task(waiter.download_instruments("NSE", tmp_path))
    await _until(lambda: dl.waiting() == 1)
    await waiter.aclose()
    server.gate.set()
    path = tmp_path / "NSE_symbols.txt"
    assert await asyncio.wait_for(first, BOUND) == path
    assert await asyncio.wait_for(second, BOUND) == path
    assert len(server.requests) == 1


async def test_client_closed_mid_download_is_not_counted(tmp_path: Path, make: Any) -> None:
    downloader: AsyncTradeSmart | None = None

    async def close_then_fail(request: httpx.Request) -> httpx.Response:
        assert downloader is not None
        await downloader.aclose()
        raise httpx.ReadError("connection cut")

    server = Server(close_then_fail, fails(lambda: httpx.ReadError("cut")), ok)
    downloader = make(server)
    first = asyncio.create_task(downloader.download_instruments("NSE", tmp_path))
    await _until(lambda: server.requests)
    others = [
        asyncio.create_task(make(server).download_instruments("NSE", tmp_path)) for _ in "abc"
    ]
    await _until(lambda: dl.waiting() == 3)
    server.gate.set()
    results = await asyncio.wait_for(asyncio.gather(first, *others, return_exceptions=True), BOUND)
    assert type(results[0]) is NetworkError
    # Not counted: one waiter tries (and fails), the next one downloads the file. Counted, the
    # two failures would have made the last two waiters raise.
    assert sum(type(r) is NetworkError for r in results[1:]) == 1
    assert results[1:].count(tmp_path / "NSE_symbols.txt") == 2
    assert len(server.requests) == 3


async def test_cancelled_downloader_keeps_its_download_for_the_waiters(
    tmp_path: Path, make: Any
) -> None:
    server = Server(ok)
    first = asyncio.create_task(make(server).download_instruments("NSE", tmp_path))
    await _until(lambda: server.requests)
    waiters = [
        asyncio.create_task(make(server).download_instruments("NSE", tmp_path)) for _ in "abcde"
    ]
    await _until(lambda: dl.waiting() == 5)
    first.cancel()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(first, BOUND)  # at once, with the GET still held
    path = tmp_path / "NSE_symbols.txt"
    assert not path.exists()
    server.gate.set()
    assert await asyncio.wait_for(asyncio.gather(*waiters), BOUND) == [path] * 5
    assert path.read_text(encoding="utf-8") == SAMPLE
    assert len(server.requests) == 1
