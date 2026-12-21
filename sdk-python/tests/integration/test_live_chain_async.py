"""``AsyncLiveOptionChain`` on a real ``AsyncTradeSmartStream`` (sdk-behaviour.md 9.4, 9.9).

The offline broker serves NFO NIFTY options over two expiries (strikes 24000..26000, step 50)
in its script master, and touchline ticks for them and for the index ``NSE|26000``.

Sync points, no fixed sleeps: the broker answers one connection's requests in order and pushes
ticks in order, so once a tick of the client's own SENTINEL key reaches ``on_message``, every
tick pushed before it has been through the reader (and so through the chain's feed). The
cooldown runs on a fake clock (``stream._chain_clock``).
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Iterable, Iterator, Sequence
from contextlib import contextmanager
from datetime import UTC, datetime, time, timedelta
from decimal import Decimal
from typing import Any

import httpx
import pytest

from tests.integration.ws_server import wait_until
from tradesmart import NotFoundError, SubscriptionLimitError, TradeSmartError
from tradesmart.analytics import ChainRow
from tradesmart.models.base import IST
from tradesmart.models.stream import (
    StreamMessage,
    TouchlineAck,
    TouchlineFeed,
    UnsubscribeAck,
)
from tradesmart.stream.async_stream import AsyncTradeSmartStream
from tradesmart.stream.live_chain import AsyncLiveOptionChain
from tradesmart.testing import OfflineBroker

UNDERLYING = "NSE|26000"
SENTINEL = "NSE|22"  # a key only the client holds: its ticks are the sync points
STRIKES = range(24000, 26001, 50)
TODAY = datetime.now(IST).date()
EXPIRIES = (TODAY + timedelta(days=3), TODAY + timedelta(days=10))


def _token(strike: int, option_type: str, expiry: int = 0) -> str:
    index = (strike - STRIKES[0]) // 50
    return str(40000 + expiry * 10000 + index * 2 + (option_type == "PE"))


def _key(strike: int, option_type: str, expiry: int = 0) -> str:
    return f"NFO|{_token(strike, option_type, expiry)}"


def _tsym(strike: int, option_type: str, expiry: int = 0) -> str:
    return f"NIFTY{EXPIRIES[expiry]:%d%b%y}{option_type[0]}{strike}".upper()


def _window_keys(strikes: Iterable[int], expiry: int = 0) -> set[str]:
    return {_key(s, t, expiry) for s in strikes for t in ("CE", "PE")}


@contextmanager
def nifty_broker() -> Iterator[OfflineBroker]:
    with OfflineBroker() as broker:
        for expiry_index, expiry in enumerate(EXPIRIES):
            for strike in STRIKES:
                for option_type in ("CE", "PE"):
                    broker.add_instrument(
                        "NFO",
                        _token(strike, option_type, expiry_index),
                        _tsym(strike, option_type, expiry_index),
                        instrument="OPTIDX",
                        expiry=expiry,
                        strike=strike,
                        option_type=option_type,
                        underlying="NIFTY",
                        lot_size=75,
                    )
        broker.add_instrument("NSE", "26000", "Nifty 50", instrument="INDEX")
        broker.add_instrument("NSE", "22", "ACC-EQ")
        yield broker


@contextmanager
def sensex_broker() -> Iterator[OfflineBroker]:
    """BFO SENSEX options as the exchange files them: the ``Symbol`` is ``BSXOPT``."""
    with OfflineBroker() as broker:
        expiry = EXPIRIES[0]
        for index, strike in enumerate((83900, 84000, 84100)):
            for offset, option_type in enumerate(("CE", "PE")):
                broker.add_instrument(
                    "BFO",
                    str(70000 + index * 2 + offset),
                    f"SENSEX{expiry:%y%b}{strike}{option_type}".upper(),
                    instrument="OPTIDX",
                    expiry=expiry,
                    strike=strike,
                    option_type=option_type,
                    underlying="BSXOPT",
                    lot_size=20,
                )
        yield broker


class FakeClock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


def _record_wire(stream: AsyncTradeSmartStream) -> list[StreamMessage]:
    """Every message the reader parses (before any holder filtering), in arrival order."""
    wire: list[StreamMessage] = []
    dispatch = stream._dispatch

    def recording(message: StreamMessage) -> None:
        wire.append(message)
        dispatch(message)

    stream._dispatch = recording  # type: ignore[method-assign]
    return wire


def _acked(wire: list[StreamMessage]) -> list[str]:
    return [m.key for m in wire if isinstance(m, TouchlineAck)]


def _unsubscribed(wire: list[StreamMessage]) -> list[str]:
    return [k for m in wire if isinstance(m, UnsubscribeAck) for k in (m.k or "").split("#")]


def _tick(broker: OfflineBroker, key: str, **fields: Any) -> None:
    exchange, _, token = key.partition("|")
    broker.tick(exchange, token, **fields)


class Sync:
    """The client's SENTINEL subscription: ``await sync()`` waits for every earlier tick."""

    def __init__(self, broker: OfflineBroker) -> None:
        self.broker = broker
        self.seen: list[StreamMessage] = []
        self._n = 0

    async def start(self, stream: AsyncTradeSmartStream) -> None:
        await stream.subscribe_touchline([SENTINEL])
        await wait_until(lambda: any(isinstance(m, TouchlineAck) for m in self.seen))

    async def __call__(self) -> None:
        self._n += 1
        price = str(self._n)
        _tick(self.broker, SENTINEL, last_price=price)
        await wait_until(
            lambda: any(
                isinstance(m, TouchlineFeed) and m.raw.get("lp") == price for m in self.seen
            )
        )


def _held_by(stream: AsyncTradeSmartStream, chain: object) -> set[str]:
    return {k for k, holders in stream._registry.chain_holders.items() if chain in holders}


def _row(chain: AsyncLiveOptionChain, strike: int, option_type: str) -> ChainRow:
    return next(r for r in chain.rows() if r.strike == strike and r.option_type == option_type)


# --- building, reading, no REST calls --------------------------------------------------------


async def test_chain_builds_from_script_master_with_no_rest_calls() -> None:
    with nifty_broker() as broker:
        broker.set_quote("NSE", "26000", last_price="25010")
        async with broker.async_stream() as stream:
            wire = _record_wire(stream)
            chain = await stream.option_chain(
                "NFO", "NIFTY", strike=25000, count=2, underlying=UNDERLYING
            )
            assert isinstance(chain, AsyncLiveOptionChain)
            assert chain.exchange == "NFO"
            assert chain.symbol == "NIFTY"
            assert chain.expiry == EXPIRIES[0]  # the nearest unexpired expiry
            assert chain.centre == Decimal(25000)
            assert chain.strikes == tuple(Decimal(s) for s in (24950, 25000, 25050, 25100))
            await wait_until(lambda: len(_acked(wire)) == 9)
            assert set(_acked(wire)) == _window_keys((24950, 25000, 25050, 25100)) | {UNDERLYING}
            rows = chain.rows()
            assert [(r.strike, r.option_type) for r in rows] == [
                (Decimal(s), t) for s in (24950, 25000, 25050, 25100) for t in ("CE", "PE")
            ]
            assert rows[0].tradingsymbol == _tsym(24950, "CE")
            assert rows[0].token == _token(24950, "CE")

            await chain.recenter(25500)
            _tick(broker, _key(25500, "CE"), last_price="12")
            await wait_until(lambda: _row(chain, 25500, "CE").last_price == Decimal(12))
            await chain.close()
        # The script-master download is not a REST call: the broker serves it apart.
        assert broker.requests == []


async def test_window_size_is_four_times_count() -> None:
    with nifty_broker() as broker:
        async with broker.async_stream() as stream:
            wire = _record_wire(stream)
            async with await stream.option_chain("NFO", "NIFTY", strike=25000, count=3) as chain:
                assert len(chain.strikes) == 6
                assert chain.strikes == tuple(
                    Decimal(s) for s in (24900, 24950, 25000, 25050, 25100, 25150)
                )
                expected = _window_keys((24900, 24950, 25000, 25050, 25100, 25150))
                assert _held_by(stream, chain) == expected
                await wait_until(lambda: len(_acked(wire)) == 12)
                assert set(_acked(wire)) == expected
                assert len(chain.rows()) == 12
            assert chain.closed
            assert stream._registry.chain_holders == {}


async def test_window_is_shorter_at_the_edge_and_expiry_picks_the_series() -> None:
    with nifty_broker() as broker:
        async with broker.async_stream() as stream:
            # A datetime expiry is taken as its date.
            when = datetime.combine(EXPIRIES[1], datetime.min.time())
            chain = await stream.option_chain("nfo", " nifty ", expiry=when, strike=24010, count=3)
            assert chain.expiry == EXPIRIES[1]
            assert chain.symbol == "NIFTY"
            assert chain.strikes == tuple(Decimal(s) for s in (24000, 24050, 24100, 24150))
            assert _held_by(stream, chain) == _window_keys((24000, 24050, 24100, 24150), 1)
            await chain.close()


async def test_rows_follow_ticks_and_snapshot_has_missing() -> None:
    with nifty_broker() as broker:
        async with broker.async_stream() as stream:
            # Acknowledgements dropped: only the tick below reaches the chain.
            dispatch = stream._dispatch

            def without_acks(message: StreamMessage) -> None:
                if not isinstance(message, TouchlineAck) or message.key == SENTINEL:
                    dispatch(message)

            stream._dispatch = without_acks  # type: ignore[method-assign]
            sync = Sync(broker)
            stream._on_message = sync.seen.append
            await sync.start(stream)

            chain = await stream.option_chain("NFO", "NIFTY", strike=25000, count=1)
            assert [r.last_price for r in chain.rows()] == [None] * 4
            assert all(r.updated_at is None for r in chain.rows())
            await sync()
            before = datetime.now(IST)
            _tick(
                broker,
                _key(25000, "CE"),
                last_price="101.5",
                bid="101",
                ask="102",
                oi="5000",
                poi="4000",
                volume="300",
                close="99",
            )
            _tick(broker, _key(25000, "PE"), oi="7500")
            await sync()

            row = _row(chain, 25000, "CE")
            assert row.last_price == Decimal("101.5")
            assert row.bid == Decimal(101)
            assert row.ask == Decimal(102)
            assert row.open_interest == Decimal(5000)
            assert row.previous_open_interest == Decimal(4000)
            assert row.volume == Decimal(300)
            assert row.close == Decimal(99)
            assert row.updated_at is not None
            assert row.updated_at.utcoffset() == timedelta(hours=5, minutes=30)
            assert row.updated_at >= before - timedelta(seconds=1)
            assert _row(chain, 25050, "CE").updated_at is None

            snap = chain.snapshot()
            assert snap.exchange == "NFO"
            assert snap.tradingsymbol == "NIFTY"
            assert snap.fetched_at.utcoffset() == timedelta(hours=5, minutes=30)
            assert [(r.strike, r.option_type) for r in snap.rows] == [
                (Decimal(25000), "CE"),
                (Decimal(25000), "PE"),
            ]
            assert snap.missing == (_tsym(25050, "CE"), _tsym(25050, "PE"))
            assert snap.pcr() == Decimal("1.5")
            await chain.close()


async def test_rows_start_with_the_acknowledgement_values() -> None:
    with nifty_broker() as broker:
        broker.set_quote("NFO", _token(25000, "PE"), last_price="88", oi="1200")
        async with broker.async_stream() as stream:
            chain = await stream.option_chain("NFO", "NIFTY", strike=25000, count=1)
            await wait_until(lambda: all(r.updated_at is not None for r in chain.rows()))
            row = _row(chain, 25000, "PE")
            assert row.last_price == Decimal(88)
            assert row.open_interest == Decimal(1200)
            assert chain.snapshot().missing == ()
            await chain.close()


# --- recentre ---------------------------------------------------------------------------------


async def test_recenter_subscribes_before_releasing_and_keeps_values() -> None:
    with nifty_broker() as broker:
        async with broker.async_stream() as stream:
            wire = _record_wire(stream)
            chain = await stream.option_chain("NFO", "NIFTY", strike=25000, count=2)
            await wait_until(lambda: len(_acked(wire)) == 8)
            _tick(broker, _key(25050, "CE"), last_price="77")
            await wait_until(lambda: _row(chain, 25050, "CE").last_price == Decimal(77))
            kept_at = _row(chain, 25050, "CE").updated_at
            mark = len(wire)

            await chain.recenter(25110)  # nearest listed strike: 25100
            assert chain.centre == Decimal(25100)
            assert chain.strikes == tuple(Decimal(s) for s in (25050, 25100, 25150, 25200))
            await wait_until(lambda: len(_unsubscribed(wire[mark:])) == 4)

            after = wire[mark:]
            new_acks = [i for i, m in enumerate(after) if isinstance(m, TouchlineAck)]
            unsub = [i for i, m in enumerate(after) if isinstance(m, UnsubscribeAck)]
            assert set(_acked(after)) == _window_keys((25150, 25200))  # kept keys not re-sent
            assert len(unsub) == 1 and max(new_acks) < unsub[0]  # t answered before the u
            assert set(_unsubscribed(after)) == _window_keys((24950, 25000))
            assert _held_by(stream, chain) == _window_keys((25050, 25100, 25150, 25200))

            kept = _row(chain, 25050, "CE")
            assert kept.last_price == Decimal(77)
            assert kept.updated_at == kept_at
            await chain.close()


async def test_auto_recenter_hysteresis_and_cooldown() -> None:
    clock = FakeClock()
    with nifty_broker() as broker:
        async with broker.async_stream() as stream:
            stream._chain_clock = clock
            sync = Sync(broker)
            stream._on_message = sync.seen.append
            await sync.start(stream)
            chain = await stream.option_chain(
                "NFO",
                "NIFTY",
                strike=25000,
                count=2,
                underlying=UNDERLYING,
                auto_recenter=True,
            )

            _tick(broker, UNDERLYING, last_price="25060")  # nearest 25050: one strike away
            await sync()
            assert chain.centre == Decimal(25000)
            assert chain._move_task is None  # no recentre was started

            _tick(broker, UNDERLYING, last_price="25095")  # nearest 25100: two strikes
            await wait_until(lambda: chain.centre == Decimal(25100))
            before = chain._move_task
            assert before is not None
            await wait_until(
                lambda: (
                    _held_by(stream, chain)
                    == _window_keys((25050, 25100, 25150, 25200)) | {UNDERLYING}
                )
            )

            clock.now += 3
            _tick(broker, UNDERLYING, last_price="25200")  # two strikes, but 3 s later
            await sync()
            assert chain.centre == Decimal(25100)
            assert chain._move_task is before  # no new recentre inside the 5 s

            clock.now += 2  # 5 s after the first recentre
            _tick(broker, UNDERLYING, last_price="25201")
            await wait_until(lambda: chain.centre == Decimal(25200))
            await chain.close()
            assert stream._registry.chain_holders == {}


async def test_without_auto_recenter_the_underlying_is_held_but_never_moves_the_chain() -> None:
    with nifty_broker() as broker:
        async with broker.async_stream() as stream:
            sync = Sync(broker)
            stream._on_message = sync.seen.append
            await sync.start(stream)
            chain = await stream.option_chain(
                "NFO", "NIFTY", strike=25000, count=1, underlying=UNDERLYING
            )
            assert UNDERLYING in _held_by(stream, chain)
            _tick(broker, UNDERLYING, last_price="25500")
            await sync()
            assert chain.centre == Decimal(25000)
            # The underlying's ticks feed the chain only: the client does not hold the key.
            assert UNDERLYING not in [
                m.key for m in sync.seen if isinstance(m, (TouchlineAck, TouchlineFeed))
            ]
            await chain.close()
            assert stream._registry.chain_holders == {}


async def test_strike_none_takes_centre_from_first_underlying_tick() -> None:
    with nifty_broker() as broker:
        async with broker.async_stream() as stream:
            wire = _record_wire(stream)
            chain = await stream.option_chain("NFO", "NIFTY", count=2, underlying=UNDERLYING)
            assert chain.centre is None
            assert chain.strikes == ()
            assert chain.rows() == ()
            assert chain.snapshot().rows == ()
            assert _held_by(stream, chain) == {UNDERLYING}  # no option contract yet
            # The acknowledgement has no price (lp 0.00): no window from it.
            await wait_until(lambda: UNDERLYING in _acked(wire))
            assert chain.rows() == ()

            _tick(broker, UNDERLYING, last_price="25030")
            await wait_until(lambda: len(chain.rows()) == 8)
            assert chain.centre == Decimal(25050)
            assert _held_by(stream, chain) == _window_keys((25000, 25050, 25100, 25150)) | {
                UNDERLYING
            }
            await chain.close()


# --- the subscription limit -------------------------------------------------------------------


def _warnings(caplog: pytest.LogCaptureFixture) -> list[str]:
    return [
        r.getMessage()
        for r in caplog.records
        if r.name.startswith("tradesmart") and r.levelno == logging.WARNING
    ]


async def test_factory_over_the_limit_raises_and_holds_nothing() -> None:
    with nifty_broker() as broker:
        async with broker.async_stream() as stream:
            await stream.subscribe_touchline([f"NFO|{90000 + i}" for i in range(995)])
            with pytest.raises(SubscriptionLimitError):
                await stream.option_chain("NFO", "NIFTY", strike=25000, count=2)
            assert stream._registry.chain_holders == {}
            assert stream._chain_feeds == {}
            assert stream._chains == {}


async def test_explicit_recenter_over_the_limit_raises_and_changes_nothing() -> None:
    with nifty_broker() as broker:
        async with broker.async_stream() as stream:
            chain = await stream.option_chain("NFO", "NIFTY", strike=25000, count=2)
            await stream.subscribe_touchline([f"NFO|{90000 + i}" for i in range(990)])
            with pytest.raises(SubscriptionLimitError):
                await chain.recenter(25300)  # 8 new keys before 2 are released: 1006
            assert chain.centre == Decimal(25000)
            assert _held_by(stream, chain) == _window_keys((24950, 25000, 25050, 25100))
            await chain.recenter(25050)  # one new strike: 1000 exactly
            assert chain.centre == Decimal(25050)
            await chain.close()


async def test_refused_first_window_waits_for_the_cooldown(
    caplog: pytest.LogCaptureFixture,
) -> None:
    clock = FakeClock()
    filler = [f"NFO|{90000 + i}" for i in range(998)]
    with nifty_broker() as broker:
        async with broker.async_stream() as stream:
            stream._chain_clock = clock
            sync = Sync(broker)
            stream._on_message = sync.seen.append
            await sync.start(stream)
            await stream.subscribe_touchline(filler)  # 999 with SENTINEL
            chain = await stream.option_chain("NFO", "NIFTY", count=2, underlying=UNDERLYING)

            _tick(broker, UNDERLYING, last_price="25000")
            await wait_until(lambda: len(_warnings(caplog)) == 1)
            assert "Subscription limit" in _warnings(caplog)[0]
            assert chain.rows() == ()
            assert _held_by(stream, chain) == {UNDERLYING}
            first = chain._move_task

            await stream.unsubscribe_touchline(filler)  # room again
            clock.now += 4
            _tick(broker, UNDERLYING, last_price="25001")
            await sync()
            assert chain._move_task is first  # no new try inside the 5 s
            assert chain.rows() == ()

            clock.now += 1
            _tick(broker, UNDERLYING, last_price="25002")
            await wait_until(lambda: len(chain.rows()) == 8)
            assert chain.centre == Decimal(25000)
            assert len(_warnings(caplog)) == 1
            await chain.close()


async def test_refused_auto_recenter_keeps_the_window_and_starts_the_cooldown(
    caplog: pytest.LogCaptureFixture,
) -> None:
    clock = FakeClock()
    with nifty_broker() as broker:
        async with broker.async_stream() as stream:
            stream._chain_clock = clock
            sync = Sync(broker)
            stream._on_message = sync.seen.append
            await sync.start(stream)
            chain = await stream.option_chain(
                "NFO",
                "NIFTY",
                strike=25000,
                count=2,
                underlying=UNDERLYING,
                auto_recenter=True,
            )
            filler = [f"NFO|{90000 + i}" for i in range(990)]  # 1 + 9 + 990 = 1000
            await stream.subscribe_touchline(filler)

            _tick(broker, UNDERLYING, last_price="25300")
            await wait_until(lambda: len(_warnings(caplog)) == 1)
            assert chain.centre == Decimal(25000)
            assert _held_by(stream, chain) == _window_keys((24950, 25000, 25050, 25100)) | {
                UNDERLYING
            }

            await stream.unsubscribe_touchline(filler)
            clock.now += 3
            _tick(broker, UNDERLYING, last_price="25301")
            await sync()
            assert chain.centre == Decimal(25000)

            clock.now += 2
            _tick(broker, UNDERLYING, last_price="25302")
            await wait_until(lambda: chain.centre == Decimal(25300))
            assert len(_warnings(caplog)) == 1
            await chain.close()


# --- script master and arguments ---------------------------------------------------------------


async def test_script_master_failure_subscribes_nothing() -> None:
    with nifty_broker() as broker:
        async with broker.async_stream() as stream:
            wire = _record_wire(stream)
            await stream._script_master_http.aclose()  # type: ignore[union-attr]
            stream._script_master_http = httpx.AsyncClient(
                transport=httpx.MockTransport(lambda request: httpx.Response(404))
            )
            with pytest.raises(NotFoundError, match="HTTP 404"):
                await stream.option_chain(
                    "NFO", "NIFTY", strike=25000, count=2, underlying=UNDERLYING
                )
            assert stream._registry.chain_holders == {}
            assert stream._chain_feeds == {}
            assert stream._chains == {}

            await stream.subscribe_touchline([SENTINEL])  # the stream is still usable
            await wait_until(lambda: SENTINEL in _acked(wire))
            assert _acked(wire) == [SENTINEL]  # no t was sent for the chain
        assert broker.requests == []


async def test_no_matching_contract_raises_value_error_before_subscribing() -> None:
    with nifty_broker() as broker:
        async with broker.async_stream() as stream:
            with pytest.raises(ValueError, match="NIFTYX"):
                await stream.option_chain("NFO", "NIFTYX", strike=25000)
            with pytest.raises(ValueError, match="NIFTY"):
                await stream.option_chain(
                    "NFO", "NIFTY", expiry=TODAY + timedelta(days=5), strike=25000
                )
            assert stream._registry.chain_holders == {}
            assert stream._chain_feeds == {}


@pytest.mark.parametrize(
    "kwargs",
    [
        {"strike": 25000, "count": 0},
        {"strike": 25000, "count": 51},
        {"strike": 25000, "count": True},
        {"strike": 25000, "count": 2.0},
        {"strike": 25000, "auto_recenter": True},
        {},
        {"strike": "abc"},
        {"strike": 25000, "underlying": "NSE|1#NSE|2"},
        {"strike": 25000, "underlying": "XYZ|1"},
        {"strike": 25000, "expiry": "2026-12-01"},
        {"exchange": "NSE", "strike": 25000},
    ],
)
async def test_invalid_arguments_raise_before_download(kwargs: dict[str, Any]) -> None:
    calls: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        return httpx.Response(404)

    with nifty_broker() as broker:
        stream = broker.async_stream()  # never connected: nothing could be sent anyway
        await stream._script_master_http.aclose()  # type: ignore[union-attr]
        stream._script_master_http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
        exchange = kwargs.pop("exchange", "NFO")
        with pytest.raises(ValueError):
            await stream.option_chain(exchange, "NIFTY", **kwargs)
        assert calls == []
        assert stream._registry.chain_holders == {}
        await stream.close()
        assert broker.requests == []


async def test_option_chain_on_a_closed_stream_raises() -> None:
    with nifty_broker() as broker:
        stream = broker.async_stream()
        await stream.close()
        with pytest.raises(TradeSmartError, match="closed"):
            await stream.option_chain("NFO", "NIFTY", strike=25000)


# --- callbacks ------------------------------------------------------------------------------


async def test_on_update_coroutine_runs_as_task_and_errors_are_logged(
    caplog: pytest.LogCaptureFixture,
) -> None:
    with nifty_broker() as broker:
        async with broker.async_stream() as stream:
            sync = Sync(broker)
            stream._on_message = sync.seen.append
            await sync.start(stream)
            updates: list[tuple[AsyncLiveOptionChain, ChainRow]] = []
            release = asyncio.Event()

            async def on_update(chain: AsyncLiveOptionChain, row: ChainRow) -> None:
                updates.append((chain, row))
                await release.wait()  # a slow callback never holds up receiving
                if row.last_price == Decimal(13):
                    raise ValueError("async callback bug")

            chain = await stream.option_chain(
                "NFO", "NIFTY", strike=25000, count=1, on_update=on_update
            )
            await wait_until(lambda: len(updates) == 4)  # one per acknowledgement
            _tick(broker, _key(25000, "CE"), last_price="13")
            await sync()  # received while every earlier on_update is still waiting
            await wait_until(lambda: len(updates) == 5)
            assert updates[-1][0] is chain
            assert updates[-1][1].last_price == Decimal(13)
            assert updates[-1][1].strike == Decimal(25000)
            release.set()
            await wait_until(
                lambda: any("on_update" in r.getMessage() for r in caplog.records if r.exc_info)
            )
            assert stream.state.value == "CONNECTED"
            await chain.close()


async def test_plain_on_update_runs_inline_and_errors_are_logged(
    caplog: pytest.LogCaptureFixture,
) -> None:
    with nifty_broker() as broker:
        async with broker.async_stream() as stream:
            sync = Sync(broker)
            stream._on_message = sync.seen.append
            await sync.start(stream)
            rows: list[ChainRow] = []

            def on_update(chain: AsyncLiveOptionChain, row: ChainRow) -> None:
                rows.append(row)
                raise ValueError("plain callback bug")

            chain = await stream.option_chain(
                "NFO", "NIFTY", strike=25000, count=1, on_update=on_update
            )
            await sync()  # the window's acknowledgements first, so they cannot land after the tick
            _tick(broker, _key(25050, "PE"), last_price="5")
            await sync()
            # Inline: done by the time the next message is through the reader.
            assert rows[-1].last_price == Decimal(5)
            errors = [
                r
                for r in caplog.records
                if r.name.startswith("tradesmart") and r.levelno == logging.ERROR and r.exc_info
            ]
            assert errors and all("on_update" in r.getMessage() for r in errors)
            # Not the stream's catch-all: the chain logs its own callback errors.
            assert not [r for r in errors if r.getMessage() == "live option chain feed raised"]
            assert stream.state.value == "CONNECTED"
            await chain.close()


# --- close and reconnect ----------------------------------------------------------------------


async def test_close_releases_and_stream_close_closes_chains() -> None:
    with nifty_broker() as broker:
        async with broker.async_stream() as stream:
            wire = _record_wire(stream)
            await stream.subscribe_touchline([_key(25000, "CE")])  # the client holds one too
            chain = await stream.option_chain(
                "NFO", "NIFTY", strike=25000, count=1, underlying=UNDERLYING
            )
            await wait_until(lambda: len(_acked(wire)) == 5)  # 25000 CE was sent once only
            _tick(broker, _key(25000, "PE"), last_price="31")
            await wait_until(lambda: _row(chain, 25000, "PE").last_price == Decimal(31))
            last = chain.rows()

            await chain.close()
            assert chain.closed
            await chain.close()  # idempotent
            await wait_until(lambda: len(_unsubscribed(wire)) == 4)
            # Every key it held, but not the one the client still holds.
            assert set(_unsubscribed(wire)) == (
                _window_keys((25000, 25050)) - {_key(25000, "CE")}
            ) | {UNDERLYING}
            assert stream._registry.chain_holders == {}
            assert stream._registry.touchline == {_key(25000, "CE")}
            assert chain not in stream._chain_feeds
            assert chain.rows() == last  # reading a closed chain returns its last values
            with pytest.raises(TradeSmartError, match="closed"):
                await chain.recenter(25100)

            other = await stream.option_chain("NFO", "NIFTY", strike=25500, count=1)
            http = stream._script_master_http
            assert http is not None
        assert other.closed  # closing the stream closes its chains
        assert stream._chain_feeds == {}
        assert stream._chains == {}
        assert http.is_closed


async def test_close_during_a_recenter_leaves_nothing_held() -> None:
    with nifty_broker() as broker:
        async with broker.async_stream() as stream:
            wire = _record_wire(stream)
            chain = await stream.option_chain(
                "NFO", "NIFTY", strike=25000, count=1, underlying=UNDERLYING
            )
            await wait_until(lambda: len(_acked(wire)) == 5)
            async with stream._send_lock:  # holds the recentre inside its subscribe
                recentre = asyncio.ensure_future(chain.recenter(25500))
                await wait_until(lambda: chain._op_lock.locked())
                closing = asyncio.ensure_future(chain.close())
                await asyncio.sleep(0)
                assert chain.closed
            await asyncio.gather(recentre, closing, return_exceptions=True)
            assert closing.exception() is None
            assert _held_by(stream, chain) == set()
            assert stream._registry.chain_holders == {}
            # Every key subscribed for it was released again: nothing is left at the broker.
            await wait_until(lambda: set(_unsubscribed(wire)) == set(_acked(wire)))


async def test_close_cancels_a_running_auto_recenter() -> None:
    clock = FakeClock()
    with nifty_broker() as broker:
        async with broker.async_stream() as stream:
            stream._chain_clock = clock
            chain = await stream.option_chain(
                "NFO",
                "NIFTY",
                strike=25000,
                count=1,
                underlying=UNDERLYING,
                auto_recenter=True,
            )
            async with stream._send_lock:  # the automatic recentre waits for the lock
                _tick(broker, UNDERLYING, last_price="25500")
                await wait_until(lambda: chain._move_task is not None)
                move = chain._move_task
                assert move is not None
                closing = asyncio.ensure_future(chain.close())
                await wait_until(move.done)  # cancelled without waiting for the send lock
            await closing
            assert move.cancelled()
            assert chain.centre == Decimal(25000)
            assert stream._registry.chain_holders == {}


async def test_reconnect_keeps_rows_and_makes_no_rest_call() -> None:
    with nifty_broker() as broker:
        async with broker.async_stream() as stream:
            wire = _record_wire(stream)
            sync = Sync(broker)
            stream._on_message = sync.seen.append
            await sync.start(stream)
            chain = await stream.option_chain("NFO", "NIFTY", strike=25000, count=1)
            await wait_until(lambda: len(_acked(wire)) == 5)
            _tick(broker, _key(25000, "CE"), last_price="40")
            await wait_until(lambda: _row(chain, 25000, "CE").last_price == Decimal(40))
            held_back = _key(25050, "PE")
            old = _row(chain, 25050, "PE")
            assert old.updated_at is not None
            ce_at = _row(chain, 25000, "CE").updated_at
            assert ce_at is not None

            # After the drop, the acknowledgement of one key never arrives.
            recording = stream._dispatch

            def holding_back(message: StreamMessage) -> None:
                if (
                    stream.reconnect_count
                    and isinstance(message, TouchlineAck)
                    and message.key == held_back
                ):
                    return
                recording(message)

            stream._dispatch = holding_back  # type: ignore[method-assign]
            mark = len(wire)
            broker.drop_stream()
            await wait_until(lambda: stream.reconnect_count == 1)
            await stream.subscribe_touchline([SENTINEL])  # answered after the replay
            await wait_until(lambda: SENTINEL in _acked(wire[mark:]))

            assert set(_acked(wire[mark:])) == (_window_keys((25000, 25050)) - {held_back}) | {
                SENTINEL
            }
            assert _row(chain, 25050, "PE") == old  # values and updated_at unchanged
            fresh = _row(chain, 25000, "CE")
            assert fresh.last_price == Decimal(40)  # the new acknowledgement's value
            assert fresh.updated_at is not None and fresh.updated_at > ce_at
            await chain.close()
        assert broker.requests == []


def test_async_live_option_chain_is_exported() -> None:
    import tradesmart
    import tradesmart.stream

    assert tradesmart.AsyncLiveOptionChain is AsyncLiveOptionChain
    assert tradesmart.stream.AsyncLiveOptionChain is AsyncLiveOptionChain
    assert "AsyncLiveOptionChain" in tradesmart.__all__


def test_chain_row_new_fields_default_to_none() -> None:
    row = ChainRow(Decimal(100), "CE", "X", "1", Decimal(1), None, None, None)
    assert (row.bid, row.ask, row.previous_open_interest, row.updated_at) == (None,) * 4


# --- fix round 1 --------------------------------------------------------------------------------


async def test_explicit_recenter_reads_the_current_script_master() -> None:
    with nifty_broker() as broker:
        async with broker.async_stream() as stream:
            chain = await stream.option_chain("NFO", "NIFTY", strike=26000, count=2)
            assert chain.strikes == (Decimal(25950), Decimal(26000))  # the top of the list
            # The script master is refreshed with a new strike (add_instrument drops the file).
            for option_type, token in (("CE", "45000"), ("PE", "45001")):
                broker.add_instrument(
                    "NFO",
                    token,
                    _tsym(26050, option_type),
                    instrument="OPTIDX",
                    expiry=EXPIRIES[0],
                    strike=26050,
                    option_type=option_type,
                    underlying="NIFTY",
                )
            await chain.recenter(26000)
            assert chain.strikes == (Decimal(25950), Decimal(26000), Decimal(26050))
            assert {"NFO|45000", "NFO|45001"} <= _held_by(stream, chain)
            assert [r.token for r in chain.rows()][-2:] == ["45000", "45001"]
            await chain.close()
        assert broker.requests == []


async def test_chain_opens_by_common_name_and_recentres() -> None:
    with sensex_broker() as broker:
        async with broker.async_stream() as stream:
            chain = await stream.option_chain("BFO", " sensex ", strike=84000, count=1)
            assert chain.symbol == "SENSEX"
            assert [r.token for r in chain.rows()] == ["70002", "70003", "70004", "70005"]
            await chain.recenter(83900)
            assert [r.token for r in chain.rows()] == ["70000", "70001", "70002", "70003"]
            assert chain.snapshot().tradingsymbol == "SENSEX"


async def test_recenter_on_a_vanished_expiry_raises_and_changes_nothing() -> None:
    with nifty_broker() as broker:
        async with broker.async_stream() as stream:
            chain = await stream.option_chain("NFO", "NIFTY", strike=25000, count=1)
            await wait_until(lambda: all(r.updated_at is not None for r in chain.rows()))
            before = (chain.centre, chain.strikes, chain.rows(), _held_by(stream, chain))
            series = chain._series
            state = broker._state
            with state.lock:  # the expiry leaves the script master
                for key in [k for k, row in state.instruments.items() if row.get("exd")]:
                    if state.instruments[key]["exd"] == EXPIRIES[0].strftime("%d-%b-%Y").upper():
                        del state.instruments[key]
            broker._forget_script_master("NFO")
            with pytest.raises(ValueError, match="NIFTY"):
                await chain.recenter(25500)
            assert (chain.centre, chain.strikes, chain.rows(), _held_by(stream, chain)) == before
            assert chain._series is series
            await chain.close()


async def test_strike_none_uses_an_underlying_price_already_known() -> None:
    with nifty_broker() as broker:
        broker.set_quote("NSE", "26000", last_price="25040")
        async with broker.async_stream() as stream:
            wire = _record_wire(stream)
            await stream.subscribe_touchline([UNDERLYING])  # the client holds it already
            await wait_until(lambda: UNDERLYING in _acked(wire))
            chain = await stream.option_chain("NFO", "NIFTY", count=1, underlying=UNDERLYING)
            # No t for the underlying (held), so no new tick: the known price sets the window.
            await wait_until(lambda: len(chain.rows()) == 4)
            assert chain.centre == Decimal(25050)
            assert _acked(wire).count(UNDERLYING) == 1
            await chain.close()


async def test_stream_close_never_waits_for_the_send_lock() -> None:
    with nifty_broker() as broker:
        stream = broker.async_stream()
        await stream.connect()
        chain = await stream.option_chain(
            "NFO", "NIFTY", strike=25000, count=1, underlying=UNDERLYING
        )
        hung = asyncio.Event()

        async def on_update(chain: AsyncLiveOptionChain, row: ChainRow) -> None:
            try:
                await hung.wait()
            finally:
                await asyncio.sleep(10)  # ignores the cancellation for longer than CLOSE_TIMEOUT

        chain._on_update = on_update
        _tick(broker, _key(25000, "CE"), last_price="3")
        await wait_until(lambda: len(chain._callbacks) >= 1)
        async with stream._send_lock:  # a chain close that sent u would wait for this
            await asyncio.wait_for(stream.close(), 5)
        assert chain.closed
        assert stream._registry.chain_holders == {}
        assert stream._chain_feeds == {}


async def test_chain_closed_while_it_starts_raises() -> None:
    with nifty_broker() as broker:
        stream = broker.async_stream()
        await stream.connect()
        async with stream._send_lock:  # the chain's first subscribe waits here
            creating = asyncio.ensure_future(
                stream.option_chain("NFO", "NIFTY", count=1, underlying=UNDERLYING)
            )
            await wait_until(lambda: bool(stream._chains))
            await stream.close()
        with pytest.raises(TradeSmartError, match="closed"):
            await creating
        assert stream._registry.chain_holders == {}
        assert stream._chains == {}
        assert stream._chain_feeds == {}


async def test_option_chain_raises_once_close_was_called() -> None:
    with nifty_broker() as broker:
        stream = broker.async_stream()
        stream._user_closed = True  # close() has begun (not finished)
        with pytest.raises(TradeSmartError, match="closed"):
            await stream.option_chain("NFO", "NIFTY", strike=25000)
        await stream.close()


async def test_terminal_error_closes_the_script_master_client() -> None:
    with nifty_broker() as broker:
        stream = broker.async_stream()
        await stream.connect()
        http = stream._script_master_http
        assert http is not None
        broker.refuse_stream_login()
        broker.drop_stream()  # the reconnect is refused: a terminal AuthenticationError
        await wait_until(lambda: stream.state.value == "CLOSED")
        await wait_until(lambda: http.is_closed)
        assert stream._script_master_http is None
        await stream.close()


async def test_stream_script_master_client_uses_the_pool_limits(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from tradesmart._transport.sync_http import pool_limits

    made: list[dict[str, Any]] = []
    real = httpx.AsyncClient

    def recording(**kwargs: Any) -> httpx.AsyncClient:
        made.append(kwargs)  # answered in memory: nothing leaves the process
        return real(transport=httpx.MockTransport(lambda request: httpx.Response(404)))

    with nifty_broker() as broker:
        stream = broker.async_stream()
        await stream._script_master_http.aclose()  # type: ignore[union-attr]
        stream._script_master_http = None  # the stream creates its own on first use
        monkeypatch.setattr(httpx, "AsyncClient", recording)
        with pytest.raises(NotFoundError):
            await stream.option_chain("NFO", "NIFTY", strike=25000)
        assert made == [{"limits": pool_limits(stream._config), "follow_redirects": False}]
        await stream.close()


async def test_strike_none_ignores_a_stale_price_of_a_released_underlying() -> None:
    with nifty_broker() as broker:
        broker.set_quote("NSE", "26000", last_price="25040")
        async with broker.async_stream() as stream:
            wire = _record_wire(stream)
            await stream.subscribe_touchline([UNDERLYING])
            await wait_until(lambda: _acked(wire).count(UNDERLYING) == 1)
            await stream.unsubscribe_touchline([UNDERLYING])  # the cache keeps lp 25040
            await wait_until(lambda: UNDERLYING in _unsubscribed(wire))
            broker.set_quote("NSE", "26000", last_price="25540")  # no one holds it: no tick

            chain = await stream.option_chain("NFO", "NIFTY", count=1, underlying=UNDERLYING)
            await wait_until(lambda: _acked(wire).count(UNDERLYING) == 2)  # a fresh t was sent
            await wait_until(lambda: chain.centre is not None)
            move = chain._move_task
            assert move is not None
            await wait_until(move.done)
            assert chain.centre == Decimal(25550)  # the new acknowledgement's price
            await chain.close()


async def test_chain_abandoned_by_a_closing_stream_acquires_nothing() -> None:
    # A stream close drops its chains first, then closes the socket: a chain whose first
    # subscribe was waiting for the send lock in that window must not register or send.
    with nifty_broker() as broker:
        stream = broker.async_stream()
        await stream.connect()
        wire = _record_wire(stream)
        sync = Sync(broker)
        stream._on_message = sync.seen.append
        async with stream._send_lock:
            creating = asyncio.ensure_future(
                stream.option_chain("NFO", "NIFTY", count=1, underlying=UNDERLYING)
            )
            await wait_until(lambda: bool(stream._chains))
            await stream._close_chains()  # the first step of a close() still in progress
        with pytest.raises(TradeSmartError, match="closed"):
            await creating
        assert stream._registry.chain_holders == {}
        await sync.start(stream)  # every request sent before it has been answered
        assert UNDERLYING not in _acked(wire)
        await stream.close()


async def test_strike_none_chain_takes_its_centre_from_another_chains_acknowledgement() -> None:
    with nifty_broker() as broker:
        broker.set_quote("NSE", "26000", last_price="25060")
        async with broker.async_stream() as stream:
            wire = _record_wire(stream)
            first = await stream.option_chain(
                "NFO", "NIFTY", strike=24500, count=1, underlying=UNDERLYING
            )
            await wait_until(lambda: UNDERLYING in _acked(wire))
            second = await stream.option_chain("NFO", "NIFTY", count=1, underlying=UNDERLYING)
            await wait_until(lambda: len(second.rows()) == 4)
            assert second.centre == Decimal(25050)  # the price first's acknowledgement cached
            assert _acked(wire).count(UNDERLYING) == 1  # no second t for the underlying
            await second.close()
            await first.close()


# --- final review fixes ------------------------------------------------------------------------


async def test_known_underlying_price_window_is_in_place_when_the_factory_returns() -> None:
    with nifty_broker() as broker:
        broker.set_quote("NSE", "26000", last_price="25040")
        async with broker.async_stream() as stream:
            wire = _record_wire(stream)
            await stream.subscribe_touchline([UNDERLYING])  # the client holds it already
            await wait_until(lambda: UNDERLYING in _acked(wire))
            chain = await stream.option_chain("NFO", "NIFTY", count=1, underlying=UNDERLYING)
            # No waiting: the first window from the known price is held before it returns.
            assert chain.centre == Decimal(25050)
            assert len(chain.rows()) == 4
            assert _held_by(stream, chain) == _window_keys((25050, 25100)) | {UNDERLYING}
            await chain.close()


async def test_cancelling_the_factory_during_its_first_window_leaves_nothing_held() -> None:
    with nifty_broker() as broker:
        broker.set_quote("NSE", "26000", last_price="25040")
        async with broker.async_stream() as stream:
            wire = _record_wire(stream)
            await stream.subscribe_touchline([UNDERLYING])
            await wait_until(lambda: UNDERLYING in _acked(wire))
            gate = asyncio.Event()
            acquire = stream._chain_acquire

            async def gated(holder: object, keys: Sequence[str]) -> list[str]:
                if any(k.startswith("NFO|") for k in keys):  # the first window's subscribe
                    await gate.wait()
                return await acquire(holder, keys)

            stream._chain_acquire = gated  # type: ignore[method-assign]
            creating = asyncio.ensure_future(
                stream.option_chain("NFO", "NIFTY", count=1, underlying=UNDERLYING)
            )
            await wait_until(lambda: any(c._move_task is not None for c in stream._chains))
            await asyncio.sleep(0.05)
            assert not creating.done()  # the factory waits for its first window
            creating.cancel()
            await asyncio.sleep(0)
            gate.set()
            with pytest.raises(asyncio.CancelledError):
                await creating
            await wait_until(lambda: stream._registry.chain_holders == {})
            assert stream._chains == {}
            assert stream._chain_feeds == {}
            assert stream._registry.touchline == {UNDERLYING}  # the client's own key stays


async def test_underlying_as_an_exchange_token_pair() -> None:
    with nifty_broker() as broker:
        async with broker.async_stream() as stream:
            chain = await stream.option_chain(
                "NFO", "NIFTY", strike=25000, count=1, underlying=("NSE", "26000")
            )
            assert UNDERLYING in _held_by(stream, chain)
            assert chain._underlying == UNDERLYING
            await chain.close()


@pytest.mark.parametrize("underlying", [("NSE", 26000), ("XYZ", "1"), ("NSE",), 26000])
async def test_invalid_underlying_shapes_raise_value_error(underlying: Any) -> None:
    with nifty_broker() as broker:
        stream = broker.async_stream()
        with pytest.raises(ValueError):
            await stream.option_chain("NFO", "NIFTY", strike=25000, underlying=underlying)
        await stream.close()


async def test_an_aware_datetime_expiry_is_read_as_its_ist_day() -> None:
    # 20:00 UTC the day before is 01:30 IST on the expiry day itself.
    at = datetime.combine(EXPIRIES[0] - timedelta(days=1), time(20, 0), tzinfo=UTC)
    with nifty_broker() as broker:
        async with broker.async_stream() as stream:
            chain = await stream.option_chain("NFO", "NIFTY", expiry=at, strike=25000, count=1)
            assert chain.expiry == EXPIRIES[0]
            await chain.close()


def _gated_script_master(stream: AsyncTradeSmartStream) -> tuple[asyncio.Event, asyncio.Event]:
    """Script-master requests wait for ``release``, then fail with 404; ``started`` is set."""
    started, release = asyncio.Event(), asyncio.Event()

    async def handler(request: httpx.Request) -> httpx.Response:
        started.set()
        await release.wait()
        return httpx.Response(404)

    stream._script_master_http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    return started, release


async def test_close_during_the_factory_download_raises_the_closed_error() -> None:
    with nifty_broker() as broker:
        stream = broker.async_stream()
        await stream.connect()
        await stream._script_master_http.aclose()  # type: ignore[union-attr]
        started, release = _gated_script_master(stream)
        creating = asyncio.ensure_future(stream.option_chain("NFO", "NIFTY", strike=25000))
        await asyncio.wait_for(started.wait(), 5)
        closing = asyncio.ensure_future(stream.close())
        await wait_until(lambda: stream._user_closed)
        release.set()
        await closing
        with pytest.raises(TradeSmartError, match="stream is closed") as info:
            await creating
        assert not isinstance(info.value, NotFoundError)


async def test_close_during_a_recenter_download_raises_the_closed_error() -> None:
    with nifty_broker() as broker:
        stream = broker.async_stream()
        await stream.connect()
        chain = await stream.option_chain("NFO", "NIFTY", strike=25000, count=1)
        await stream._script_master_http.aclose()  # type: ignore[union-attr]
        started, release = _gated_script_master(stream)
        broker._forget_script_master("NFO")  # the recentre downloads again
        recentre = asyncio.ensure_future(chain.recenter(25500))
        await asyncio.wait_for(started.wait(), 5)
        closing = asyncio.ensure_future(stream.close())
        await wait_until(lambda: stream._user_closed)
        release.set()
        await closing
        with pytest.raises(TradeSmartError, match="closed") as info:
            await recentre
        assert not isinstance(info.value, NotFoundError)


async def test_stream_close_never_delivers_a_chain_key_to_the_client() -> None:
    # While a stream close waits for the chains' cancelled callbacks, the keys only they held
    # must not reach the client's iterator or handlers.
    with nifty_broker() as broker:
        stream = broker.async_stream()
        await stream.connect()
        delivered: list[StreamMessage] = []
        stream._on_message = delivered.append
        stream._iterating = True
        chain = await stream.option_chain("NFO", "NIFTY", strike=25000, count=1)
        await wait_until(lambda: all(r.updated_at is not None for r in chain.rows()))
        stuck = asyncio.Event()

        async def on_update(chain: AsyncLiveOptionChain, row: ChainRow) -> None:
            try:
                await asyncio.Event().wait()
            finally:
                stuck.set()
                await asyncio.sleep(0.5)  # outlives its cancellation for a while

        chain._on_update = on_update
        _tick(broker, _key(25000, "CE"), last_price="3")
        await wait_until(lambda: len(chain._callbacks) >= 1)
        closing = asyncio.ensure_future(stream.close())
        await asyncio.wait_for(stuck.wait(), 5)  # the close now waits for the callback
        _tick(broker, _key(25000, "PE"), last_price="4")  # a key only the chain held
        await asyncio.sleep(0.2)  # the reader is still running: it reads the tick
        await closing
        chain_keys = _window_keys((25000, 25050))
        for message in [*delivered, *stream._iter_buffer.drain()]:
            assert not (
                isinstance(message, (TouchlineAck, TouchlineFeed)) and message.key in chain_keys
            ), message


async def test_a_row_read_while_a_tick_is_received_never_mixes_two_ticks() -> None:
    """Two chains hold the same key; the one fed first reads the other's row in its inline
    ``on_update``: the stream has merged the tick, the other chain is not fed yet. That row is
    the other chain's row before the tick or after it, never the new price with the old
    ``updated_at`` (Java production readiness Task 6)."""
    key = _key(25000, "CE")
    with nifty_broker() as broker:
        broker.set_quote("NFO", _token(25000, "CE"), last_price="100")
        async with broker.async_stream() as stream:
            sync = Sync(broker)
            stream._on_message = sync.seen.append
            await sync.start(stream)
            chains: dict[str, AsyncLiveOptionChain] = {}
            seen: list[tuple[str, ChainRow]] = []

            def reading(name: str, other: str) -> Any:
                def on_update(chain: AsyncLiveOptionChain, row: ChainRow) -> None:
                    if row.token == _token(25000, "CE") and other in chains:
                        seen.append((other, _row(chains[other], 25000, "CE")))

                return on_update

            chains["a"] = await stream.option_chain(
                "NFO", "NIFTY", strike=25000, count=1, on_update=reading("a", "b")
            )
            await sync()  # chain a's acknowledgements are through
            chains["b"] = await stream.option_chain(
                "NFO", "NIFTY", strike=25000, count=1, on_update=reading("b", "a")
            )
            await sync()
            before = {name: _row(chain, 25000, "CE") for name, chain in chains.items()}
            assert before["a"].last_price == Decimal(100)
            seen.clear()
            _tick(broker, key, last_price="123.45")
            await sync()
            after = {name: _row(chain, 25000, "CE") for name, chain in chains.items()}
            assert {row.last_price for row in after.values()} == {Decimal("123.45")}
            assert len(seen) == 2
            for other, row in seen:
                assert row in (before[other], after[other]), _pairs(
                    row, before[other], after[other]
                )
            for chain in chains.values():
                await chain.close()


def _pairs(*rows: ChainRow) -> list[tuple[Decimal | None, datetime | None]]:
    """(last price, updated_at) of each row: the read, then the row before and after the tick."""
    return [(row.last_price, row.updated_at) for row in rows]


async def test_a_depth_message_changes_the_row_values_but_not_updated_at() -> None:
    """Rows read the stream's merged snapshot (9.9), depth messages included; ``updated_at``
    stays the receive time of the last touchline message."""
    token = _token(25000, "CE")
    with nifty_broker() as broker:
        broker.set_quote("NFO", token, last_price="100", bid="99")
        async with broker.async_stream() as stream:
            chain = await stream.option_chain("NFO", "NIFTY", strike=25000, count=1)
            await wait_until(lambda: _row(chain, 25000, "CE").updated_at is not None)
            before = _row(chain, 25000, "CE")
            assert before.bid == Decimal(99)
            broker.set_quote("NFO", token, bid="77")  # not pushed: only the depth ack has it
            await stream.subscribe_depth([_key(25000, "CE")])
            await wait_until(lambda: _row(chain, 25000, "CE").bid == Decimal(77))
            after = _row(chain, 25000, "CE")
            assert (after.last_price, after.updated_at) == (before.last_price, before.updated_at)
            await chain.close()


async def test_a_key_held_before_reads_the_stream_values_at_once_with_no_updated_at() -> None:
    """A key the client held before gets no new acknowledgement: the chain reads the values
    the stream already has, with ``updated_at`` null until its next touchline message."""
    with nifty_broker() as broker:
        broker.set_quote("NFO", _token(25000, "CE"), last_price="100")
        async with broker.async_stream() as stream:
            sync = Sync(broker)
            stream._on_message = sync.seen.append
            await sync.start(stream)
            await stream.subscribe_touchline([_key(25000, "CE")])
            await sync()  # the client's acknowledgement is through
            chain = await stream.option_chain("NFO", "NIFTY", strike=25000, count=1)
            row = _row(chain, 25000, "CE")
            assert (row.last_price, row.updated_at) == (Decimal(100), None)
            snapshot = chain.snapshot()
            assert _tsym(25000, "CE") not in snapshot.missing
            assert [r.last_price for r in snapshot.rows if r.token == row.token] == [Decimal(100)]
            await chain.close()


async def test_a_key_released_and_acquired_again_has_no_old_updated_at() -> None:
    """The chain releases a key the client still holds, the client alone gets a tick, the chain
    acquires the key again (no new acknowledgement): its row has that tick's values and no
    ``updated_at`` (the chain received nothing for it since), until its next touchline message."""
    key = _key(25000, "CE")
    with nifty_broker() as broker:
        async with broker.async_stream() as stream:
            sync = Sync(broker)
            stream._on_message = sync.seen.append
            await sync.start(stream)
            chain = await stream.option_chain("NFO", "NIFTY", strike=25000, count=1)
            await sync()
            _tick(broker, key, last_price="111")
            await sync()
            await stream.subscribe_touchline([key])  # the client holds it too (no new ack)
            await sync()
            assert _row(chain, 25000, "CE").updated_at is not None
            await chain.recenter(25500)  # released by the chain, still held by the client
            _tick(broker, key, last_price="222")  # reaches the client only
            await sync()
            await chain.recenter(25000)  # acquired again: no new acknowledgement
            back = _row(chain, 25000, "CE")
            assert (back.last_price, back.updated_at) == (Decimal(222), None)
            _tick(broker, key, last_price="333")
            await sync()
            fresh = _row(chain, 25000, "CE")
            assert fresh.last_price == Decimal(333) and fresh.updated_at is not None
            await chain.close()


async def test_a_closed_chain_keeps_its_last_values() -> None:
    """A closed chain's row does not follow a later tick of a key the client still holds."""
    key = _key(25000, "CE")
    with nifty_broker() as broker:
        async with broker.async_stream() as stream:
            sync = Sync(broker)
            stream._on_message = sync.seen.append
            await sync.start(stream)
            chain = await stream.option_chain("NFO", "NIFTY", strike=25000, count=1)
            await stream.subscribe_touchline([key])
            _tick(broker, key, last_price="111")
            await sync()
            last = _row(chain, 25000, "CE")
            assert last.last_price == Decimal(111) and last.updated_at is not None
            await chain.close()
            _tick(broker, key, last_price="222")  # the client still holds the key
            await sync()
            assert stream.snapshot(key)["lp"] == "222"  # type: ignore[index]
            assert _row(chain, 25000, "CE") == last
            assert [r for r in chain.snapshot().rows if r.token == last.token] == [last]


async def test_a_release_cancelled_before_it_ran_keeps_the_values_of_keys_still_held() -> None:
    """A window move cancelled while its release waits for the send lock (a slow send, a
    replay, a sync ``recenter()`` timeout) has released nothing: the chain still holds the
    dropped keys and keeps their values and time, so a later move back reads them at once."""
    key = _key(25000, "CE")
    with nifty_broker() as broker:
        async with broker.async_stream() as stream:
            sync = Sync(broker)
            stream._on_message = sync.seen.append
            await sync.start(stream)
            chain = await stream.option_chain("NFO", "NIFTY", strike=25000, count=1)
            await sync()
            _tick(broker, key, last_price="111")
            await sync()
            before = _row(chain, 25000, "CE")
            acquire = stream._chain_acquire

            async def acquire_then_hold_the_send_lock(holder: object, keys: Any) -> list[str]:
                sent = await acquire(holder, keys)
                await stream._send_lock.acquire()  # the release that follows has to wait
                return sent

            stream._chain_acquire = acquire_then_hold_the_send_lock  # type: ignore[method-assign]
            move = asyncio.ensure_future(chain.recenter(25500))
            # Committed: no await between the commit and the release's wait for the lock.
            await wait_until(lambda: chain.centre == Decimal(25500))
            move.cancel()
            with pytest.raises(asyncio.CancelledError):
                await move
            stream._send_lock.release()
            stream._chain_acquire = acquire  # type: ignore[method-assign]
            assert key in _held_by(stream, chain)  # nothing was released

            await chain.recenter(25000)  # the key is still held: no acquire
            assert _row(chain, 25000, "CE") == before
            assert _tsym(25000, "CE") not in chain.snapshot().missing
            await chain.close()
