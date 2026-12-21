"""``LiveOptionChain`` on a real ``TradeSmartStream`` (sdk-behaviour.md 2.6, 9.9).

The same offline broker series as ``test_live_chain_async.py``. The sync stream runs its
callbacks on the ``tradesmart-callbacks`` thread; the tests wait with ``wait_until_sync``.
"""

from __future__ import annotations

import asyncio
import threading
from decimal import Decimal
from typing import Any

import httpx
import pytest

import tradesmart
import tradesmart.stream
from tests.integration.test_live_chain_async import (
    EXPIRIES,
    UNDERLYING,
    _key,
    _pairs,
    _tick,
    _window_keys,
    nifty_broker,
    sensex_broker,
)
from tests.integration.ws_server import wait_until_sync
from tradesmart import RequestTimeoutError, SubscriptionLimitError, TradeSmartError
from tradesmart.analytics import ChainRow, OptionChainSnapshot
from tradesmart.models.stream import StreamMessage, TouchlineAck, TouchlineFeed
from tradesmart.stream import LiveOptionChain, TradeSmartStream

CALLBACK_THREAD = "tradesmart-callbacks"
TICKED = {Decimal(p) for p in ("1", "2", "3", "4")}


def _row(chain: LiveOptionChain, strike: int, option_type: str) -> ChainRow:
    return next(r for r in chain.rows() if r.strike == strike and r.option_type == option_type)


def _held(stream: TradeSmartStream, chain: LiveOptionChain) -> set[str]:
    holders = stream._stream._registry.chain_holders
    return {k for k, h in holders.items() if chain._chain in h}


def test_live_option_chain_is_exported() -> None:
    assert tradesmart.LiveOptionChain is LiveOptionChain
    assert tradesmart.stream.LiveOptionChain is LiveOptionChain
    assert "LiveOptionChain" in tradesmart.__all__
    assert "LiveOptionChain" in tradesmart.stream.__all__


def test_sync_chain_rows_and_recenter() -> None:
    with nifty_broker() as broker, broker.stream() as stream:
        chain = stream.option_chain("NFO", "NIFTY", strike=25000, count=1, underlying=UNDERLYING)
        assert isinstance(chain, LiveOptionChain)
        assert chain.exchange == "NFO"
        assert chain.symbol == "NIFTY"
        assert chain.expiry == EXPIRIES[0]
        assert chain.centre == Decimal(25000)
        assert chain.strikes == (Decimal(25000), Decimal(25050))
        assert not chain.closed
        assert _held(stream, chain) == _window_keys((25000, 25050)) | {UNDERLYING}

        _tick(broker, _key(25050, "PE"), last_price="5")
        wait_until_sync(lambda: _row(chain, 25050, "PE").last_price == Decimal(5))
        assert [(r.strike, r.option_type) for r in chain.rows()] == [
            (Decimal(s), t) for s in (25000, 25050) for t in ("CE", "PE")
        ]
        snapshot = chain.snapshot()
        assert isinstance(snapshot, OptionChainSnapshot)
        assert snapshot.tradingsymbol == "NIFTY"

        chain.recenter(25500)
        assert chain.centre == Decimal(25500)
        assert chain.strikes == (Decimal(25500), Decimal(25550))
        assert _held(stream, chain) == _window_keys((25500, 25550)) | {UNDERLYING}
        _tick(broker, _key(25500, "CE"), last_price="12")
        wait_until_sync(lambda: _row(chain, 25500, "CE").last_price == Decimal(12))

        with chain:
            pass
        assert chain.closed
        chain.close()  # idempotent
        assert stream._stream._registry.chain_holders == {}
        with pytest.raises(TradeSmartError, match="closed"):
            chain.recenter(25000)
    assert broker.requests == []  # the script master is the only HTTP traffic


def test_sync_chain_opens_by_common_name_and_recentres() -> None:
    with sensex_broker() as broker, broker.stream() as stream:
        chain = stream.option_chain("BFO", " sensex ", strike=84000, count=1)
        assert chain.symbol == "SENSEX"
        chain.recenter(83900)
        assert [r.token for r in chain.rows()] == ["70000", "70001", "70002", "70003"]
        assert chain.snapshot().tradingsymbol == "SENSEX"


def test_on_update_runs_on_callback_thread() -> None:
    events: list[tuple[str, str, str | None]] = []

    def on_touchline(message: TouchlineAck | TouchlineFeed) -> None:
        if isinstance(message, TouchlineFeed):
            events.append(("touchline", threading.current_thread().name, message.raw.get("lp")))

    def on_update(chain: LiveOptionChain, row: ChainRow) -> None:
        assert isinstance(chain, LiveOptionChain)
        price = None if row.last_price is None else str(row.last_price)
        name = f"update {int(row.strike)} {row.option_type}"
        events.append((name, threading.current_thread().name, price))

    def ticked() -> list[tuple[str, str, str | None]]:
        return [e for e in events if e[2] in ("7", "9")]

    with nifty_broker() as broker, broker.stream(on_touchline=on_touchline) as stream:
        stream.subscribe_touchline([_key(25000, "CE")])  # the client holds one key too
        chain = stream.option_chain("NFO", "NIFTY", strike=25000, count=1, on_update=on_update)
        # Acknowledgements of the three keys the chain subscribed (25000 CE was held).
        wait_until_sync(lambda: len(events) == 3)

        _tick(broker, _key(25000, "CE"), last_price="7")  # client and chain
        _tick(broker, _key(25050, "PE"), last_price="9")  # chain only
        wait_until_sync(lambda: len(ticked()) == 3)
        events_7 = [e for e in ticked() if e[2] == "7"]
        # The client's on_touchline first, then the chain's on_update for the same tick.
        assert events_7 == [
            ("touchline", CALLBACK_THREAD, "7"),
            ("update 25000 CE", CALLBACK_THREAD, "7"),
        ]
        # A tick only the chain holds never reaches the client: on_update alone.
        assert [e for e in ticked() if e[2] == "9"] == [("update 25050 PE", CALLBACK_THREAD, "9")]
        chain.close()


def test_on_update_error_goes_to_on_error() -> None:
    errors: list[BaseException] = []
    threads: list[str] = []

    def on_error(exc: BaseException) -> None:
        threads.append(threading.current_thread().name)
        errors.append(exc)

    def on_update(chain: LiveOptionChain, row: ChainRow) -> None:
        raise ValueError("on_update bug")

    with nifty_broker() as broker, broker.stream(on_error=on_error) as stream:
        chain = stream.option_chain("NFO", "NIFTY", strike=25000, count=1, on_update=on_update)
        _tick(broker, _key(25000, "PE"), last_price="3")
        wait_until_sync(lambda: any(str(e) == "on_update bug" for e in errors))
        assert all(isinstance(e, ValueError) for e in errors)
        assert set(threads) == {CALLBACK_THREAD}
        assert stream.state.value == "CONNECTED"
        chain.close()


class _AsyncCallable:
    async def __call__(self, chain: LiveOptionChain, row: ChainRow) -> None:
        return None


@pytest.mark.parametrize("callback", ["function", "object"])
def test_async_on_update_rejected(callback: str) -> None:
    async def on_update(chain: LiveOptionChain, row: ChainRow) -> None:
        return None

    handler: Any = on_update if callback == "function" else _AsyncCallable()
    with nifty_broker() as broker, broker.stream() as stream:
        with pytest.raises(TypeError, match="on_update"):
            stream.option_chain("NFO", "NIFTY", strike=25000, count=1, on_update=handler)
        assert stream._stream._registry.chain_holders == {}
        assert stream._stream._chains == {}
    # Rejected without a stream too: before anything is downloaded or subscribed.
    with nifty_broker() as broker, pytest.raises(TypeError, match="on_update"):
        broker.stream().option_chain("NFO", "NIFTY", strike=25000, on_update=handler)


def test_bad_arguments_raise_value_error() -> None:
    with nifty_broker() as broker, broker.stream() as stream:
        with pytest.raises(ValueError, match="count"):
            stream.option_chain("NFO", "NIFTY", strike=25000, count=0)
        with pytest.raises(ValueError, match="NIFTYX"):
            stream.option_chain("NFO", "NIFTYX", strike=25000)
        assert stream._stream._chains == {}


def test_stop_closes_chains() -> None:
    with nifty_broker() as broker:
        stream = broker.stream()
        stream.start()
        chain = stream.option_chain("NFO", "NIFTY", strike=25000, count=1)
        _tick(broker, _key(25000, "CE"), last_price="4")
        wait_until_sync(lambda: _row(chain, 25000, "CE").last_price == Decimal(4))
        stream.stop()
        assert chain.closed
        # A closed chain still reads its last values (read after stop: the reader merges the
        # snapshot before the chain stamps updated_at, so an earlier read can be torn).
        assert _row(chain, 25000, "CE").last_price == Decimal(4)
        assert len(chain.rows()) == 4
        chain.close()  # no-op once the stream has stopped
        with pytest.raises(TradeSmartError):
            chain.recenter(25100)
        assert stream._stream._registry.chain_holders == {}


def test_option_chain_before_start_raises() -> None:
    with nifty_broker() as broker:
        stream = broker.stream()
        with pytest.raises(TradeSmartError, match="start"):
            stream.option_chain("NFO", "NIFTY", strike=25000)
        stream.start()
        stream.stop()
        with pytest.raises(TradeSmartError, match="closed"):
            stream.option_chain("NFO", "NIFTY", strike=25000)


def test_receive_path_limit_error_goes_to_on_error() -> None:
    errors: list[BaseException] = []
    seen: list[StreamMessage] = []
    filler = [f"NFO|{90000 + i}" for i in range(999)]
    with nifty_broker() as broker:
        stream = broker.stream(on_error=errors.append, on_message=seen.append)
        with stream:
            stream.subscribe_touchline(filler)
            chain = stream.option_chain("NFO", "NIFTY", count=2, underlying=UNDERLYING)
            _tick(broker, UNDERLYING, last_price="25000")  # the first window would need 1008
            wait_until_sync(lambda: bool(errors))
            assert isinstance(errors[0], SubscriptionLimitError)
            assert chain.rows() == ()
            assert stream.state.value == "CONNECTED"
            chain.close()


def test_on_update_from_a_callback_can_read_and_close_the_chain() -> None:
    reads: list[int] = []
    done = threading.Event()

    def on_update(chain: LiveOptionChain, row: ChainRow) -> None:
        reads.append(len(chain.rows()))
        chain.close()  # blocking calls work on the callback thread
        done.set()

    with nifty_broker() as broker, broker.stream() as stream:
        chain = stream.option_chain("NFO", "NIFTY", strike=25000, count=1, on_update=on_update)
        _tick(broker, _key(25000, "CE"), last_price="2")
        assert done.wait(30)
        assert reads[0] == 4
        assert chain.closed
        wait_until_sync(lambda: stream._stream._registry.chain_holders == {})


def test_updates_of_chain_only_keys_merge_while_callbacks_lag() -> None:
    gate = threading.Event()
    blocked = threading.Event()
    prices: list[str | None] = []

    def on_touchline(message: TouchlineAck | TouchlineFeed) -> None:
        if isinstance(message, TouchlineFeed):
            blocked.set()
            gate.wait(30)  # the callback thread lags behind

    def on_update(chain: LiveOptionChain, row: ChainRow) -> None:
        if row.strike == 25050 and row.option_type == "PE" and row.last_price in TICKED:
            prices.append(str(row.last_price))

    with nifty_broker() as broker, broker.stream(on_touchline=on_touchline) as stream:
        stream.subscribe_touchline(["NSE|22"])
        chain = stream.option_chain("NFO", "NIFTY", strike=25000, count=1, on_update=on_update)
        _tick(broker, "NSE|22", last_price="1")
        assert blocked.wait(30)
        for price in ("1", "2", "3"):
            _tick(broker, _key(25050, "PE"), last_price=price)
        wait_until_sync(lambda: (stream.snapshot(_key(25050, "PE")) or {}).get("lp") == "3")
        gate.set()
        wait_until_sync(lambda: prices == ["3"])
        _tick(broker, _key(25050, "PE"), last_price="4")
        wait_until_sync(lambda: prices == ["3", "4"])
        chain.close()


def test_stop_sends_no_unsubscribe_for_the_chain() -> None:
    sent: list[dict[str, str]] = []
    with nifty_broker() as broker:
        stream = broker.stream()
        inner = stream._stream
        send = inner._send_locked

        async def recording(msg: dict[str, str]) -> None:
            sent.append(msg)
            await send(msg)

        inner._send_locked = recording  # type: ignore[method-assign]
        stream.start()
        chain = stream.option_chain("NFO", "NIFTY", strike=25000, count=1, underlying=UNDERLYING)
        assert any(m.get("t") == "t" for m in sent)
        stream.stop()
        assert chain.closed
        assert [m for m in sent if m.get("t") == "u"] == []


def test_on_update_returning_an_awaitable_is_reported_once() -> None:
    errors: list[BaseException] = []
    calls: list[str] = []

    async def handler(row: ChainRow) -> None:
        return None

    def on_update(chain: LiveOptionChain, row: ChainRow) -> Any:
        if row.last_price in TICKED:
            calls.append(str(row.last_price))
        return handler(row)  # a plain function that returns a coroutine

    with nifty_broker() as broker, broker.stream(on_error=errors.append) as stream:
        chain = stream.option_chain("NFO", "NIFTY", strike=25000, count=1, on_update=on_update)
        for price in ("1", "2"):
            _tick(broker, _key(25000, "CE"), last_price=price)
            wait_until_sync(lambda price=price: price in calls)  # type: ignore[misc]
        type_errors = [e for e in errors if isinstance(e, TypeError)]
        assert len(type_errors) == 1
        assert "on_update" in str(type_errors[0])
        assert errors == type_errors
        chain.close()


def test_chain_without_on_update_builds_no_rows_per_tick() -> None:
    with nifty_broker() as broker, broker.stream() as stream:
        chain = stream.option_chain("NFO", "NIFTY", strike=25000, count=1)
        assert chain._chain._on_update is None
        _tick(broker, _key(25000, "CE"), last_price="2")
        wait_until_sync(lambda: _row(chain, 25000, "CE").last_price == Decimal(2))
        chain.close()


def test_close_while_the_stream_is_stopping_does_not_raise() -> None:
    outcome: list[object] = []

    def on_update(chain: LiveOptionChain, row: ChainRow) -> None:
        if row.last_price != Decimal(6) or outcome:
            return
        stream.stop()  # from a callback: only requests the shutdown
        try:
            chain.close()
        except BaseException as exc:
            outcome.append(exc)
        else:
            outcome.append("closed")

    with nifty_broker() as broker:
        stream = broker.stream()
        stream.start()
        chain = stream.option_chain("NFO", "NIFTY", strike=25000, count=1, on_update=on_update)
        _tick(broker, _key(25000, "CE"), last_price="6")
        wait_until_sync(lambda: bool(outcome))
        assert outcome == ["closed"]
        stream.stop()
        assert chain.closed


def test_known_underlying_price_rows_are_filled_when_the_factory_returns() -> None:
    with nifty_broker() as broker, broker.stream() as stream:
        broker.set_quote("NSE", "26000", last_price="25040")
        stream.subscribe_touchline([UNDERLYING])
        wait_until_sync(lambda: stream.snapshot(UNDERLYING) is not None)
        chain = stream.option_chain("NFO", "NIFTY", count=1, underlying=UNDERLYING)
        assert chain.centre == Decimal(25050)
        assert len(chain.rows()) == 4
        chain.close()


def test_chain_call_timeouts_say_what_happened(monkeypatch: pytest.MonkeyPatch) -> None:
    async def hang(request: httpx.Request) -> httpx.Response:
        await asyncio.sleep(30)  # cancelled when the sync call gives up
        return httpx.Response(404)

    with nifty_broker() as broker, broker.stream() as stream:
        chain = stream.option_chain("NFO", "NIFTY", strike=25000, count=1)
        old = stream._stream._script_master_http
        assert old is not None
        stream._submit(old.aclose)
        stream._stream._script_master_http = httpx.AsyncClient(transport=httpx.MockTransport(hang))
        broker._forget_script_master("NFO")  # the next read downloads (and hangs)
        monkeypatch.setattr(stream, "_chain_timeout", lambda: 0.3)

        with pytest.raises(RequestTimeoutError) as created:
            stream.option_chain("NFO", "NIFTY", strike=25000, count=1)
        assert "restored on reconnect" not in str(created.value)
        assert "live option chain was not created within 0.3s" in str(created.value)

        with pytest.raises(RequestTimeoutError) as moved:
            chain.recenter(25500)
        assert "restored on reconnect" not in str(moved.value)
        assert "recentre did not finish within 0.3s" in str(moved.value)
        assert chain.centre == Decimal(25000)

        loop = stream._loop
        assert loop is not None
        holding = threading.Event()

        async def hold_send_lock() -> None:
            async with stream._stream._send_lock:  # the chain's release waits for it
                holding.set()
                await asyncio.sleep(1.0)

        held = asyncio.run_coroutine_threadsafe(hold_send_lock(), loop)
        assert holding.wait(5)
        with pytest.raises(RequestTimeoutError) as closed:
            chain.close()
        assert "restored on reconnect" not in str(closed.value)
        assert "close did not finish within 0.3s" in str(closed.value)
        assert chain.closed
        held.result(5)
        wait_until_sync(lambda: stream._stream._registry.chain_holders == {})


def test_rows_read_on_another_thread_while_a_tick_is_received_never_mix_two_ticks() -> None:
    """A read on another thread after the stream merged a tick and before the chain was fed
    (the stream thread held there) returns the row before the tick, never the new price with
    the old ``updated_at`` (Java production readiness Task 6)."""
    token = _key(25000, "CE").partition("|")[2]
    with nifty_broker() as broker, broker.stream() as stream:
        broker.set_quote("NFO", token, last_price="100")
        chain = stream.option_chain("NFO", "NIFTY", strike=25000, count=1)
        wait_until_sync(lambda: _row(chain, 25000, "CE").updated_at is not None)
        before = _row(chain, 25000, "CE")
        assert before.last_price == Decimal(100)

        inner = stream._stream
        feed = inner._chain_feeds[chain._chain]
        merged = threading.Event()
        read = threading.Event()

        def held(message: StreamMessage) -> None:
            if message.raw.get("tk") == token and message.raw.get("lp") == "123.45":
                merged.set()  # the stream has merged the tick into its snapshot
                read.wait(10)
            feed(message)

        inner._chain_feeds[chain._chain] = held
        try:
            _tick(broker, _key(25000, "CE"), last_price="123.45")
            assert merged.wait(10)
            assert inner.snapshot(_key(25000, "CE"))["lp"] == "123.45"  # type: ignore[index]
            during = _row(chain, 25000, "CE")
            during_snapshot = next(
                r for r in chain.snapshot().rows if r.token == token and r.option_type == "CE"
            )
        finally:
            read.set()
        wait_until_sync(lambda: _row(chain, 25000, "CE").updated_at != before.updated_at)
        after = _row(chain, 25000, "CE")
        assert after.last_price == Decimal("123.45")
        assert during in (before, after), _pairs(during, before, after)
        assert during_snapshot in (before, after), _pairs(during_snapshot, before, after)
        chain.close()
