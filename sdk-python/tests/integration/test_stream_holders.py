"""Touchline key holders on a real ``AsyncTradeSmartStream`` (sdk-behaviour.md 9.4, 9.9).

A live chain is a holder of touchline keys next to the client. These tests drive the stream's
internal holder calls (``_chain_acquire`` / ``_chain_release`` / ``_chain_feeds``, used by the
live chain) against the offline broker, and run ``chain_holders.json`` over the wire against the
recording mock server.

Sync points, no fixed sleeps: the broker answers one connection's requests in order through one
queue, so the ``tk`` for a later subscribe arrives after the reply to every earlier request (a
``uk`` for a ``u``, a ``tk`` per ``t`` key), and a tick of a later instrument arrives after the
ticks pushed before it.
"""

from __future__ import annotations

import asyncio
import json
from collections import Counter
from collections.abc import Callable, Iterable
from pathlib import Path
from typing import Any

import pytest

from tests.integration.ws_server import MockWsServer, wait_until
from tradesmart import ClientConfig, SubscriptionLimitError
from tradesmart.models.stream import (
    StreamMessage,
    TouchlineAck,
    TouchlineFeed,
    UnknownMessage,
    UnsubscribeAck,
)
from tradesmart.stream.async_stream import AsyncTradeSmartStream
from tradesmart.testing import OfflineBroker

VECTORS = (
    Path(__file__).resolve().parents[3] / "specifications" / "conformance" / "chain_holders.json"
)
SENTINEL = "NFO|1009"  # a key only the client holds: its ticks are the sync points


def _record_wire(stream: AsyncTradeSmartStream) -> list[StreamMessage]:
    """Every message the reader parses (before any holder filtering), in arrival order."""
    wire: list[StreamMessage] = []
    dispatch = stream._dispatch

    def recording(message: StreamMessage) -> None:
        wire.append(message)
        dispatch(message)

    stream._dispatch = recording  # type: ignore[method-assign]
    return wire


def _keys(messages: Iterable[StreamMessage], kind: type[StreamMessage]) -> list[str]:
    return [m.key for m in messages if isinstance(m, kind)]  # type: ignore[attr-defined]


def _touchline_keys(messages: Iterable[StreamMessage]) -> list[str]:
    return [m.key for m in messages if isinstance(m, (TouchlineAck, TouchlineFeed))]


def _count(messages: list[StreamMessage], kind: type[StreamMessage], key: str) -> Callable[[], int]:
    return lambda: _keys(messages, kind).count(key)


def _tick(broker: OfflineBroker, key: str, price: str) -> None:
    exchange, _, token = key.partition("|")
    broker.tick(exchange, token, last_price=price)


# --- Review Focus 1: the client's unsubscribe never unsubscribes a chain-held key ---------


async def test_client_unsubscribe_keeps_chain_key() -> None:
    with OfflineBroker() as broker:
        seen: list[StreamMessage] = []
        async with broker.async_stream(on_message=seen.append) as stream:
            wire = _record_wire(stream)
            fed: list[StreamMessage] = []
            stream._chain_feeds["A"] = fed.append
            await stream.subscribe_touchline(["NFO|1001", SENTINEL])
            await stream._chain_acquire("A", ["NFO|1001", "NFO|1002"])
            await wait_until(lambda: set(_keys(wire, TouchlineAck)) >= {"NFO|1001", "NFO|1002"})

            await stream.unsubscribe_touchline(["NFO|1001"])
            # Round trip: this ack comes after the uk the broker would send for a u.
            await stream.subscribe_touchline([SENTINEL])
            await wait_until(lambda: _count(wire, TouchlineAck, SENTINEL)() == 2)
            assert not [m for m in wire if isinstance(m, UnsubscribeAck)]  # no u was sent

            mark = len(seen)
            _tick(broker, "NFO|1001", "101")
            _tick(broker, SENTINEL, "9")
            await wait_until(lambda: SENTINEL in _keys(seen[mark:], TouchlineFeed))
            # The broker still streams NFO|1001 (it got no u) and the chain receives it ...
            assert "NFO|1001" in _keys(fed, TouchlineFeed)
            # ... but the client, which unsubscribed, no longer does.
            assert "NFO|1001" not in _touchline_keys(seen[mark:])
            assert stream._registry.touchline == {"NFO|1001", "NFO|1002", SENTINEL}
            assert not stream._registry.client_holds("NFO|1001")


async def test_chain_only_ticks_never_reach_client_handlers() -> None:
    with OfflineBroker() as broker:
        seen: list[StreamMessage] = []
        gate = asyncio.Event()

        async def on_message(message: StreamMessage) -> None:
            seen.append(message)
            await gate.wait()  # holds the dispatcher: what follows queues in the backlog

        async with broker.async_stream(on_message=on_message) as stream:
            stream.__aiter__()  # iteration consumes too
            fed: list[StreamMessage] = []
            stream._chain_feeds["A"] = fed.append
            await stream.subscribe_touchline([SENTINEL])
            await wait_until(lambda: len(seen) == 1)  # the dispatcher is now blocked
            await stream._chain_acquire("A", ["NFO|1001"])
            # The broker streams only subscribed keys: tick once it has answered the t.
            await wait_until(_count(fed, TouchlineAck, "NFO|1001"))
            for price in ("101", "102", "103", "104", "105"):
                _tick(broker, "NFO|1001", price)
            await wait_until(lambda: _keys(fed, TouchlineFeed).count("NFO|1001") == 5)

            assert _keys(fed, TouchlineAck) == ["NFO|1001"]  # the chain got its ack too
            assert len(stream._buffer) == 0  # nothing entered the client's backlog
            assert stream._buffer.merged_count == 0

            _tick(broker, SENTINEL, "9")  # a client tick does enter it: the measure works
            await wait_until(lambda: len(stream._buffer) == 1)
            gate.set()

            iterated: list[StreamMessage] = []
            while SENTINEL not in _keys(iterated, TouchlineFeed):
                iterated.append(await asyncio.wait_for(stream.__anext__(), 5))
            await wait_until(lambda: len(seen) == 2)
            assert _touchline_keys(seen) == [SENTINEL, SENTINEL]
            assert _touchline_keys(iterated) == [SENTINEL, SENTINEL]


async def test_client_resubscribe_still_sends_t() -> None:
    with OfflineBroker() as broker:
        seen: list[StreamMessage] = []
        async with broker.async_stream(on_message=seen.append) as stream:
            fed: list[StreamMessage] = []
            stream._chain_feeds["A"] = fed.append
            await stream._chain_acquire("A", ["NFO|1001"])
            await wait_until(_count(fed, TouchlineAck, "NFO|1001"))
            assert _touchline_keys(seen) == []  # the chain's ack is not the client's

            await stream.subscribe_touchline(["NFO|1001"])  # held already: still sends t
            await wait_until(lambda: _count(seen, TouchlineAck, "NFO|1001")() == 1)
            await stream.unsubscribe_touchline(["NFO|1001"])  # the chain holds it: no u
            await stream.subscribe_touchline(["NFO|1001"])  # sends t again
            await wait_until(lambda: _count(seen, TouchlineAck, "NFO|1001")() == 2)

            assert not [m for m in seen if isinstance(m, UnsubscribeAck)]
            assert _keys(fed, TouchlineAck) == ["NFO|1001"] * 3  # one ack per t


async def test_a_raising_chain_feed_is_logged_and_never_stops_the_reader(
    caplog: pytest.LogCaptureFixture,
) -> None:
    with OfflineBroker() as broker:
        seen: list[StreamMessage] = []
        async with broker.async_stream(on_message=seen.append) as stream:

            def broken_feed(message: StreamMessage) -> None:
                raise ValueError("chain bug")

            stream._chain_feeds["A"] = broken_feed
            await stream._chain_acquire("A", ["NFO|1001"])
            await stream.subscribe_touchline([SENTINEL])  # answered after the t for NFO|1001
            await wait_until(lambda: SENTINEL in _keys(seen, TouchlineAck))
            _tick(broker, SENTINEL, "9")
            await wait_until(lambda: SENTINEL in _keys(seen, TouchlineFeed))
            assert stream.state.value == "CONNECTED"
            assert stream._chain_feeds["A"] is broken_feed
        errors = [r for r in caplog.records if r.name.startswith("tradesmart") and r.exc_info]
        assert [r.getMessage() for r in errors] == ["live option chain feed raised"]


# --- Review Focus 2: holder changes during a reconnect's replay are sent exactly once -----


@pytest.mark.parametrize("order", ["before_replay", "queued_behind_replay"])
async def test_holder_change_during_replay_sent_once(order: str) -> None:
    with OfflineBroker() as broker:
        async with broker.async_stream() as stream:
            wire = _record_wire(stream)
            await stream.subscribe_touchline([SENTINEL])
            await stream._chain_acquire("A", ["NFO|1001", "NFO|1002"])
            await wait_until(lambda: len(_keys(wire, TouchlineAck)) == 3)

            lock_held_by_replay: list[bool] = []
            changes: list[asyncio.Future[None]] = []
            mark: list[int] = []

            async def holder_changes() -> None:
                lock_held_by_replay.append(stream._send_lock.locked())
                await stream._chain_acquire("B", ["NFO|1002", "NFO|1003"])
                await stream._chain_release("A", ["NFO|1001", "NFO|1002"])

            open_and_authenticate = stream._open_and_authenticate

            async def reopen(*, initial: bool) -> Any:
                ws = await open_and_authenticate(initial=initial)
                mark.append(len(wire))
                if order == "before_replay":
                    await holder_changes()  # registry only: the stream is not CONNECTED
                else:
                    send = ws.send

                    async def yielding_send(message: Any, *args: Any, **kwargs: Any) -> None:
                        await asyncio.sleep(0)  # the replay yields while holding the lock
                        await send(message, *args, **kwargs)

                    ws.send = yielding_send  # type: ignore[method-assign]
                    # Starts once the replay (which runs next) holds the send lock.
                    changes.append(asyncio.ensure_future(holder_changes()))
                return ws

            stream._open_and_authenticate = reopen  # type: ignore[method-assign]
            broker.drop_stream()
            await wait_until(lambda: stream.reconnect_count == 1)
            await asyncio.gather(*changes)
            # Round trip: every reply to the replay and the holder changes arrives before it.
            await stream.subscribe_touchline([SENTINEL])
            await wait_until(lambda: _count(wire[mark[0] :], TouchlineAck, SENTINEL)() == 2)

            after = wire[mark[0] :]
            acked = Counter(_keys(after, TouchlineAck))
            unacked = [m.k for m in after if isinstance(m, UnsubscribeAck)]
            if order == "before_replay":
                assert lock_held_by_replay == [False]
                # The replay alone sends the held keys; NFO|1001 was released before it.
                assert acked == {"NFO|1002": 1, "NFO|1003": 1, SENTINEL: 2}
                assert unacked == []
            else:
                assert lock_held_by_replay == [True]  # the changes waited for the replay
                # The replay sent A's keys; B then sent only NFO|1003, A's release only u 1001.
                assert acked == {"NFO|1001": 1, "NFO|1002": 1, "NFO|1003": 1, SENTINEL: 2}
                assert unacked == ["NFO|1001"]
            assert stream._registry.touchline == {"NFO|1002", "NFO|1003", SENTINEL}

            # Releasing the last holder leaves nothing subscribed at the broker.
            await stream._chain_release("B", ["NFO|1002", "NFO|1003"])
            await wait_until(
                lambda: (
                    "NFO|1002#NFO|1003"
                    in [m.k for m in wire[mark[0] :] if isinstance(m, UnsubscribeAck)]
                )
            )
            settled = len(wire)
            for key in ("NFO|1001", "NFO|1002", "NFO|1003", SENTINEL):
                _tick(broker, key, "7")
            await wait_until(lambda: SENTINEL in _keys(wire[settled:], TouchlineFeed))
            assert _touchline_keys(wire[settled:]) == [SENTINEL]
            assert stream._registry.touchline == {SENTINEL}
            assert stream._registry.chain_holders == {}


async def test_acquire_over_limit_sends_nothing() -> None:
    with OfflineBroker() as broker:
        async with broker.async_stream() as stream:
            wire = _record_wire(stream)
            client = [f"NFO|{2000 + i}" for i in range(999)]
            await stream.subscribe_touchline(client)
            await wait_until(lambda: len(_keys(wire, TouchlineAck)) == 999)

            with pytest.raises(SubscriptionLimitError):
                await stream._chain_acquire("A", ["NFO|5000", "NFO|5001"])
            assert stream._registry.chain_holders == {}
            assert stream._registry.touchline == set(client)

            # Round trip on a held key: a t for the refused keys would be answered first.
            await stream.subscribe_touchline([client[0]])
            await wait_until(lambda: _count(wire, TouchlineAck, client[0])() == 2)
            assert not {"NFO|5000", "NFO|5001"} & set(_keys(wire, TouchlineAck))

            # Keys already held do not count twice: 999 + 1 new key is exactly the limit.
            await stream._chain_acquire("A", [*client, "NFO|5000"])
            await wait_until(_count(wire, TouchlineAck, "NFO|5000"))
            assert _count(wire, TouchlineAck, client[0])() == 2  # only the new key was sent


# --- chain_holders.json over the wire -----------------------------------------------------


def _cases() -> list[dict[str, Any]]:
    cases: list[dict[str, Any]] = json.loads(VECTORS.read_text(encoding="utf-8"))["cases"]
    return cases


async def _apply_step(stream: AsyncTradeSmartStream, step: dict[str, Any]) -> None:
    op, holder, keys = step["op"], step["holder"], step["keys"]
    if op == "client_sub":
        await stream.subscribe_touchline(keys)
    elif op == "client_unsub":
        await stream.unsubscribe_touchline(keys)
    elif op == "chain_acquire":
        await stream._chain_acquire(holder, keys)
    else:
        await stream._chain_release(holder, keys)


async def _sent_by_step(
    srv: MockWsServer, stream: AsyncTradeSmartStream, step: dict[str, Any], number: int
) -> list[dict[str, Any]]:
    """Run the step; the server's requests up to a marker the stream sends right after it."""
    received = srv.received_on(1)
    start = len(received)
    await _apply_step(stream, step)
    marker = {"t": "zz_step", "n": str(number)}
    await stream._send_if_connected(marker)
    await wait_until(lambda: marker in received[start:])
    return received[start : received.index(marker, start)]


async def _delivered(
    srv: MockWsServer, seen: list[StreamMessage], keys: list[str], number: int
) -> list[str]:
    """Push a tick for every key, then a marker; the keys whose tick reached on_message."""
    mark = len(seen)
    for key in keys:
        exchange, _, token = key.partition("|")
        await srv.send({"t": "tf", "e": exchange, "tk": token, "lp": "1.00"})
    sync = {"t": "zz_sync", "n": str(number)}
    await srv.send(sync)
    await wait_until(
        lambda: any(isinstance(m, UnknownMessage) and m.raw == sync for m in seen[mark:])
    )
    return sorted(_keys(seen[mark:], TouchlineFeed))


@pytest.mark.parametrize("case", _cases(), ids=lambda case: case["name"])
async def test_chain_holders_vector_over_the_wire(case: dict[str, Any]) -> None:
    case_keys = sorted({key for step in case["steps"] for key in step["keys"]})
    seen: list[StreamMessage] = []
    async with MockWsServer() as srv:
        config = ClientConfig(ws_url=srv.url, heartbeat_interval=5.0, ws_auth_timeout=2.0)
        stream = AsyncTradeSmartStream("TEST123", "tok", config=config, on_message=seen.append)
        async with stream:
            for number, step in enumerate(case["steps"], 1):
                where = f"step {number} ({step['op']} {step['holder']} {step['keys']})"
                sent = await _sent_by_step(srv, stream, step, number)
                for kind in ("t", "u"):
                    wire_keys = [k for m in sent if m["t"] == kind for k in m["k"].split("#")]
                    assert sorted(wire_keys) == sorted(step["expect_sent"][kind]), where
                delivered = await _delivered(srv, seen, case_keys, number)
                assert delivered == step["expect_client_delivered"], where
