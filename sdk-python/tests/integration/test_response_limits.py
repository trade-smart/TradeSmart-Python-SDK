"""REST response limits: a 32 MiB body cap and a total deadline of 6 x ``read_timeout``.

Every test runs the real clients, sync and async, against ``httpx.MockTransport`` with a body
streamed in chunks; the deadline clock is the transport's ``use_time`` hook.
"""

from __future__ import annotations

import gzip
from collections.abc import AsyncIterator, Callable, Iterator
from typing import Any

import httpx
import pytest

from tradesmart import (
    AsyncTradeSmart,
    ClientConfig,
    Exchange,
    NetworkError,
    OrderStatusUnknownError,
    OrderType,
    Product,
    RequestTimeoutError,
    TradeSmart,
    TransactionType,
)
from tradesmart._transport.limits import MAX_RESPONSE_BYTES

MIB = 1024 * 1024
MODES = ["sync", "async"]
PLACE_KW: dict[str, Any] = dict(
    exchange=Exchange.NSE,
    tradingsymbol="INFY-EQ",
    quantity=1,
    transaction_type=TransactionType.BUY,
    product=Product.CNC,
    order_type=OrderType.LIMIT,
    price=1234.5,
)


class Clock:
    """The fake deadline (and rate-limiter) clock."""

    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


class Body(httpx.SyncByteStream, httpx.AsyncByteStream):
    """A response body streamed chunk by chunk; ``tick`` runs before each chunk."""

    def __init__(self, chunks: list[bytes], tick: Callable[[], None]) -> None:
        self.chunks = chunks
        self.tick = tick
        self.closed = False

    def __iter__(self) -> Iterator[bytes]:
        for chunk in self.chunks:
            self.tick()
            yield chunk

    async def __aiter__(self) -> AsyncIterator[bytes]:
        for chunk in self.chunks:
            self.tick()
            yield chunk

    def close(self) -> None:
        self.closed = True

    async def aclose(self) -> None:
        self.closed = True


class Server:
    """``MockTransport`` handler: a fresh ``Body`` for every request, counted."""

    def __init__(
        self,
        chunks: list[bytes],
        *,
        tick: Callable[[], None] = lambda: None,
        headers: dict[str, str] | None = None,
    ) -> None:
        self.chunks = chunks
        self.tick = tick
        self.headers = headers or {}
        self.bodies: list[Body] = []

    @property
    def calls(self) -> int:
        return len(self.bodies)

    def __call__(self, request: httpx.Request) -> httpx.Response:
        body = Body(self.chunks, self.tick)
        self.bodies.append(body)
        return httpx.Response(200, stream=body, headers=self.headers)


async def _no_sleep(seconds: float) -> None:
    return None


async def invoke(
    mode: str,
    server: Server,
    call: Callable[[Any], Any],
    *,
    clock: Clock | None = None,
    **config: Any,
) -> Any:
    """Run ``call(client)`` on a client of ``mode`` whose HTTP goes to ``server``."""
    clock = clock or Clock()
    settings = ClientConfig(**config)
    if mode == "sync":
        http = httpx.Client(transport=httpx.MockTransport(server))
        with TradeSmart("TEST123", access_token="t", config=settings, http_client=http) as client:
            client._transport.use_time(clock, lambda seconds: None)
            return call(client)
    ahttp = httpx.AsyncClient(transport=httpx.MockTransport(server))
    async with AsyncTradeSmart(
        "TEST123", access_token="t", config=settings, http_client=ahttp
    ) as aclient:
        aclient._transport.use_time(clock, _no_sleep)
        return await call(aclient)


def over_cap() -> list[bytes]:
    """33 MiB in 1 MiB chunks: past ``MAX_RESPONSE_BYTES``."""
    chunk = b" " * MIB
    return [chunk] * 33


def slow(clock: Clock) -> Callable[[], None]:
    """Each chunk takes 25 s: the third ends past the 60 s deadline (read_timeout 10)."""

    def tick() -> None:
        clock.now += 25.0

    return tick


def all_closed(server: Server) -> bool:
    return bool(server.bodies) and all(body.closed for body in server.bodies)


def test_cap_is_32_mib() -> None:
    assert MAX_RESPONSE_BYTES == 32 * MIB


@pytest.mark.parametrize("mode", MODES)
async def test_read_over_cap_is_network_error_not_retried(mode: str) -> None:
    server = Server(over_cap())
    with pytest.raises(NetworkError) as info:
        await invoke(mode, server, lambda c: c.holdings(), max_retries=2)
    assert str(info.value) == "Holdings: network error (ResponseTooLarge)"
    assert info.value.__context__ is None and info.value.__cause__ is None
    assert server.calls == 1
    assert all_closed(server)


@pytest.mark.parametrize("mode", MODES)
async def test_read_past_deadline_is_timeout_and_retried(mode: str) -> None:
    clock = Clock()
    server = Server([b"[]"] * 4, tick=slow(clock))
    with pytest.raises(RequestTimeoutError) as info:
        await invoke(
            mode, server, lambda c: c.holdings(), clock=clock, max_retries=2, read_timeout=10
        )
    assert str(info.value) == "Holdings: request timed out"
    assert info.value.__context__ is None
    assert server.calls == 3  # max_retries + 1
    assert all_closed(server)


@pytest.mark.parametrize("mode", MODES)
async def test_read_inside_deadline_succeeds(mode: str) -> None:
    clock = Clock()
    server = Server([b'{"stat":', b'"Ok"}'], tick=slow(clock))  # 50 s: inside the 60 s deadline
    reply = await invoke(
        mode,
        server,
        lambda c: c.request("Limits", {}, state_changing=False),
        clock=clock,
        read_timeout=10,
    )
    assert reply == {"stat": "Ok"}
    assert server.calls == 1 and all_closed(server)


@pytest.mark.parametrize("mode", MODES)
async def test_order_over_cap_is_unknown(mode: str) -> None:
    server = Server(over_cap())
    with pytest.raises(OrderStatusUnknownError) as info:
        await invoke(mode, server, lambda c: c.place_order(**PLACE_KW), max_retries=2)
    assert "ResponseTooLarge after the request was sent" in str(info.value)
    assert "check orders() before retrying" in str(info.value)
    assert info.value.__context__ is None
    assert server.calls == 1
    assert all_closed(server)


@pytest.mark.parametrize("mode", MODES)
async def test_order_past_deadline_is_unknown(mode: str) -> None:
    clock = Clock()
    server = Server([b"{}"] * 4, tick=slow(clock))
    with pytest.raises(OrderStatusUnknownError) as info:
        await invoke(
            mode,
            server,
            lambda c: c.place_order(**PLACE_KW),
            clock=clock,
            max_retries=2,
            read_timeout=10,
        )
    assert "ResponseDeadlineExceeded after the request was sent" in str(info.value)
    assert info.value.__context__ is None
    assert server.calls == 1
    assert all_closed(server)


@pytest.mark.parametrize("mode", MODES)
async def test_gzip_counts_decoded_bytes(mode: str) -> None:
    wire = gzip.compress(b" " * (33 * MIB))
    assert len(wire) < MIB
    chunks = [wire[i : i + 1024] for i in range(0, len(wire), 1024)]
    server = Server(chunks, headers={"Content-Encoding": "gzip"})
    with pytest.raises(NetworkError, match=r"\(ResponseTooLarge\)"):
        await invoke(mode, server, lambda c: c.holdings(), max_retries=2)
    assert server.calls == 1
    assert all_closed(server)


@pytest.mark.parametrize("mode", MODES)
async def test_normal_reply_unchanged(mode: str) -> None:
    server = Server([b'{"stat":"Ok",', b'"note":"x"}'])
    assert await invoke(mode, server, lambda c: c.request("Limits", {}, state_changing=False)) == {
        "stat": "Ok",
        "note": "x",
    }
    assert all_closed(server)


@pytest.mark.parametrize("mode", MODES)
async def test_normal_reply_uses_the_charset_header(mode: str) -> None:
    text = '{"stat":"Ok","note":"café"}'
    server = Server(
        [text.encode("iso-8859-1")],
        headers={"Content-Type": "application/json; charset=iso-8859-1"},
    )
    assert await invoke(mode, server, lambda c: c.request("Limits", {}, state_changing=False)) == {
        "stat": "Ok",
        "note": "café",
    }


@pytest.mark.parametrize("mode", MODES)
async def test_undecodable_bytes_are_replaced(mode: str) -> None:
    server = Server([b'{"stat":"Ok","note":"a\xffb"}'])  # not UTF-8; no charset
    assert await invoke(mode, server, lambda c: c.request("Limits", {}, state_changing=False)) == {
        "stat": "Ok",
        "note": "a�b",
    }
