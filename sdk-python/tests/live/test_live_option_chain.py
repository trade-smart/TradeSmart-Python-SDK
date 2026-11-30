"""Live, read-only: the streaming live option chain (NFO NIFTY, nearest expiry). Opt-in.

``stream.option_chain("NFO", "NIFTY", strike=None, count=2, underlying=<nearest NIFTY future>)``
on ``TradeSmartStream`` and ``AsyncTradeSmartStream``: wait for a priced row and a real feed
update (a second message for one contract, after its subscription acknowledgement), check the
window's shape and sanity, read ``snapshot()`` with ``pcr()`` / ``max_pain()``, recentre on a
neighbouring listed strike, close. Only touchline subscriptions are made (4 x 2 contracts plus
the future); nothing is placed, modified or cancelled. The chain sends no REST request; the
script master (already downloaded once per session by the resolver) is its only HTTP traffic.

Skips, never fails, when the market is closed (no priced row within the wait), when no NIFTY
contract is found, or when the subscription limit refuses the chain. Any other stream error fails.
"""

from __future__ import annotations

import asyncio
import contextlib
import threading
import time
from collections import Counter
from collections.abc import Callable, Mapping, Sequence
from datetime import UTC, date, datetime
from decimal import Decimal, InvalidOperation
from typing import Any

import httpx
import pytest

from tests.live._helpers import (
    CASES,
    Contract,
    ContractResolver,
    nearest_option,
    parse_expiry,
    resolve_or_skip,
)
from tradesmart import (
    AsyncLiveOptionChain,
    AsyncTradeSmartStream,
    LiveOptionChain,
    SubscriptionLimitError,
    TradeSmart,
    TradeSmartError,
    TradeSmartStream,
)
from tradesmart.analytics import ChainRow, OptionChainSnapshot

pytestmark = [pytest.mark.live, pytest.mark.nfo]

EXCHANGE = "NFO"
SYMBOL = "NIFTY"
COUNT = 2
STREAM_WAIT_SECONDS = 20.0  # the stream suite's tick wait
POLL_SECONDS = 0.25
PRICE_FIELDS = ("last_price", "close", "bid", "ask", "open_interest", "volume")
PRICE_FIELDS_ALL = (*PRICE_FIELDS, "previous_open_interest")


@pytest.fixture
def nifty_future(resolver: ContractResolver) -> Contract:
    """The nearest NIFTY future: the chain's underlying (its price centres the window)."""
    case = next(c for c in CASES if c.segment == "nfo" and c.kind == "fut")
    return resolve_or_skip(resolver, case)


@pytest.fixture
def nifty_rows(resolver: ContractResolver) -> Sequence[Mapping[str, str]]:
    """The NFO script master, downloaded once per session (no further download here)."""
    try:
        return resolver.rows(EXCHANGE)
    except (TradeSmartError, ValueError, httpx.HTTPError) as error:
        pytest.skip(f"NFO script master unavailable: {type(error).__name__}: {error}")


def _key(contract: Contract) -> str:
    return f"{contract.exchange}|{contract.token}"


def _priced(rows: Sequence[ChainRow]) -> bool:
    return any(row.last_price is not None for row in rows)


def _decimal(value: Any) -> Decimal | None:
    if value is None:
        return None
    try:
        number = Decimal(str(value))
    except InvalidOperation:
        return None
    return number if number.is_finite() else None


def _neighbour(strikes: Sequence[Decimal], centre: Decimal) -> Decimal:
    """The listed strike next to the centre (above it, or below it at the window's top)."""
    index = list(strikes).index(centre)
    return strikes[index + 1] if index + 1 < len(strikes) else strikes[index - 1]


def _script_master_options(
    rows: Sequence[Mapping[str, str]],
) -> dict[str, tuple[Decimal | None, str, date | None]]:
    """``TradingSymbol`` -> (strike, option type, expiry) of the NIFTY NFO options."""
    found: dict[str, tuple[Decimal | None, str, date | None]] = {}
    for row in rows:
        if (
            row.get("Exchange", "").strip().upper() == EXCHANGE
            and row.get("Symbol", "").strip().upper() == SYMBOL
            and row.get("Instrument", "").strip().upper().startswith("OPT")
        ):
            found[row.get("TradingSymbol", "").strip()] = (
                _decimal(row.get("StrikePrice" if "StrikePrice" in row else "Strike", "").strip()),
                row.get("OptionType", "").strip().upper(),
                parse_expiry(row.get("Expiry")),
            )
    return found


def _check_window(
    rows: Sequence[ChainRow],
    strikes: Sequence[Decimal],
    centre: Decimal | None,
    expiry: date,
    listed: Mapping[str, tuple[Decimal | None, str, date | None]],
    underlying_price: Decimal | None,
) -> None:
    """Shape and sanity of one window: never a check of market values."""
    assert rows, "the chain has no row"
    assert list(strikes) == sorted(set(strikes)), f"strikes not sorted/unique: {strikes}"
    assert 1 <= len(strikes) <= 2 * COUNT, f"window of {len(strikes)} strikes for count={COUNT}"
    assert centre is not None and centre in strikes, f"centre {centre} not in {strikes}"
    if underlying_price is not None and len(strikes) > 1:
        span = strikes[-1] - strikes[0]
        assert abs(centre - underlying_price) <= span, (
            f"centre {centre} far from the underlying {underlying_price} (window {span})"
        )
    keys = [(row.strike, row.option_type) for row in rows]
    assert keys == sorted(keys, key=lambda k: (k[0], k[1] != "CE")), "rows not sorted"
    assert len(set(keys)) == len(keys), "duplicate rows"
    assert {row.strike for row in rows} == set(strikes), "rows and strikes differ"
    now = datetime.now(UTC)
    for row in rows:
        assert row.option_type in {"CE", "PE"}, row.option_type
        assert row.tradingsymbol in listed, f"{row.tradingsymbol} is not a listed NIFTY option"
        strike, option_type, listed_expiry = listed[row.tradingsymbol]
        assert (strike, option_type) == (row.strike, row.option_type), row.tradingsymbol
        assert listed_expiry == expiry, f"{row.tradingsymbol}: expiry {listed_expiry} != {expiry}"
        for name in PRICE_FIELDS_ALL:
            value: Decimal | None = getattr(row, name)
            assert value is None or (value.is_finite() and value >= 0), f"{name}={value!r}"
        if row.updated_at is not None:
            assert row.updated_at.tzinfo is not None, "updated_at is naive"
            assert row.updated_at <= now, f"updated_at in the future: {row.updated_at}"


def _check_snapshot(snapshot: OptionChainSnapshot, strikes: Sequence[Decimal]) -> dict[str, Any]:
    pcr_oi = snapshot.pcr()
    pcr_volume = snapshot.pcr("volume")
    pain = snapshot.max_pain()
    for ratio in (pcr_oi, pcr_volume):
        assert ratio is None or (ratio.is_finite() and ratio >= 0)
    if pain is not None:
        assert pain.strike in strikes, f"max pain {pain.strike} outside the window"
    return {
        "snapshot_rows": len(snapshot.rows),
        "snapshot_missing": len(snapshot.missing),
        "pcr_oi": pcr_oi,
        "pcr_volume": pcr_volume,
        "max_pain": pain.strike if pain else None,
    }


def _shape(rows: Sequence[ChainRow]) -> dict[str, Any]:
    """Counts only: which fields were present across the rows (redacted shape, no values)."""
    return {
        "rows": len(rows),
        "priced_rows": sum(1 for r in rows if r.last_price is not None),
        "present": {
            name: sum(1 for r in rows if getattr(r, name) is not None)
            for name in (*PRICE_FIELDS_ALL, "updated_at")
        },
    }


def _no_feed_reason(reconnects: int) -> str:
    """The skip reason when no feed update arrived before the deadline."""
    if reconnects:
        return f"reconnected during the wait ({reconnects}x); feed not proven"
    return (
        "market closed: only subscription acknowledgements, no feed update within "
        f"{STREAM_WAIT_SECONDS:.0f} s"
    )


def _expected_expiry(rows: Sequence[Mapping[str, str]]) -> date:
    option = nearest_option(rows, EXCHANGE, SYMBOL)
    if option is None or option.expiry is None:
        pytest.skip(f"no unexpired {SYMBOL} option on {EXCHANGE}")
    return option.expiry


# --------------------------------------------------------------------------- callbacks stream


def test_live_option_chain_sync(
    shared_client: TradeSmart,
    nifty_future: Contract,
    nifty_rows: Sequence[Mapping[str, str]],
    observe: Callable[..., object],
) -> None:
    expiry = _expected_expiry(nifty_rows)
    listed = _script_master_options(nifty_rows)
    errors: list[BaseException] = []
    updates: list[float] = []
    per_key: Counter[tuple[int, str]] = Counter()
    priced = threading.Event()
    fed = threading.Event()

    def on_update(chain: LiveOptionChain, row: ChainRow) -> None:
        updates.append(time.monotonic())
        if row.last_price is not None:
            priced.set()
        # Each window key gets one subscription acknowledgement per connection; a second message
        # for the same key on the same connection is a real feed update (the market is live, not
        # just the ack's last values). Keyed by the reconnect count: after a reconnect every key
        # is acknowledged again, which must not read as a feed update.
        key = (stream.reconnect_count, row.token)
        per_key[key] += 1
        if per_key[key] >= 2:
            fed.set()

    def fail_on_real_errors() -> None:
        other = [e for e in errors if not isinstance(e, SubscriptionLimitError)]
        assert not other, f"stream errors: {[f'{type(e).__name__}: {e}' for e in other]}"

    stream = TradeSmartStream.from_client(shared_client, on_error=errors.append)
    stream.start()
    began = time.monotonic()
    try:
        try:
            chain = stream.option_chain(
                EXCHANGE,
                SYMBOL,
                strike=None,
                count=COUNT,
                underlying=_key(nifty_future),
                on_update=on_update,
            )
        except SubscriptionLimitError as refused:
            pytest.skip(f"subscription limit refused the chain: {refused}")
        except ValueError as missing:
            pytest.skip(f"no {SYMBOL} contract for the chain: {missing}")
        opened = time.monotonic()
        with chain:
            deadline = opened + STREAM_WAIT_SECONDS
            while not (priced.is_set() or _priced(chain.rows())) and time.monotonic() < deadline:
                priced.wait(POLL_SECONDS)
            fail_on_real_errors()
            if any(isinstance(e, SubscriptionLimitError) for e in errors):
                pytest.skip("subscription limit refused the chain's first window")
            if not _priced(chain.rows()):
                pytest.skip(f"market closed: no priced row within {STREAM_WAIT_SECONDS:.0f} s")
            first_price = time.monotonic()
            while not fed.is_set() and time.monotonic() < deadline:
                fed.wait(POLL_SECONDS)
            fail_on_real_errors()
            if not fed.is_set():
                pytest.skip(_no_feed_reason(stream.reconnect_count))
            feeds = sum(1 for n in per_key.copy().values() if n >= 2)
            snapshot_of_underlying = stream.snapshot(_key(nifty_future)) or {}
            underlying_price = _decimal(snapshot_of_underlying.get("lp"))
            rows = chain.rows()
            assert chain.exchange == EXCHANGE and chain.symbol == SYMBOL
            assert chain.expiry == expiry, f"expiry {chain.expiry} != nearest {expiry}"
            _check_window(rows, chain.strikes, chain.centre, expiry, listed, underlying_price)
            readings = _check_snapshot(chain.snapshot(), chain.strikes)
            assert chain.centre is not None
            target = _neighbour(chain.strikes, chain.centre)
            try:
                chain.recenter(target)
            except SubscriptionLimitError as refused:
                pytest.skip(f"subscription limit refused the recentre: {refused}")
            assert chain.centre == target, f"recentre to {target} left the centre {chain.centre}"
            assert target in chain.strikes
            _check_window(chain.rows(), chain.strikes, chain.centre, expiry, listed, None)
        assert chain.closed, "the chain is not closed after its with block"
        assert chain.rows(), "a closed chain still reads its last values"
    finally:
        stream.stop()
    observe(
        flavour="sync",
        expiry=str(expiry),
        strikes=[str(s) for s in chain.strikes],
        centre=str(chain.centre),
        recentred_to=str(target),
        open_seconds=round(opened - began, 3),
        first_price_seconds=round(first_price - began, 3),
        updates=len(updates),
        fed_keys=feeds,
        reconnects=stream.reconnect_count,
        errors=[type(e).__name__ for e in errors],
        **_shape(rows),
        **readings,
    )
    assert not errors, f"stream errors: {[type(e).__name__ for e in errors]}"


# --------------------------------------------------------------------------- asyncio stream


async def test_live_option_chain_async(
    shared_client: TradeSmart,
    nifty_future: Contract,
    nifty_rows: Sequence[Mapping[str, str]],
    observe: Callable[..., object],
) -> None:
    expiry = _expected_expiry(nifty_rows)
    listed = _script_master_options(nifty_rows)
    updates: list[float] = []
    per_key: Counter[tuple[int, str]] = Counter()
    priced = asyncio.Event()
    fed = asyncio.Event()

    def on_update(chain: AsyncLiveOptionChain, row: ChainRow) -> None:
        updates.append(time.monotonic())
        if row.last_price is not None:
            priced.set()
        # As in the sync test: per (reconnect count, key), the second message is a feed update.
        key = (stream.reconnect_count, row.token)
        per_key[key] += 1
        if per_key[key] >= 2:
            fed.set()

    began = time.monotonic()
    async with AsyncTradeSmartStream.from_client(shared_client) as stream:
        try:
            chain = await stream.option_chain(
                EXCHANGE,
                SYMBOL,
                strike=None,
                count=COUNT,
                underlying=_key(nifty_future),
                on_update=on_update,
            )
        except SubscriptionLimitError as refused:
            pytest.skip(f"subscription limit refused the chain: {refused}")
        except ValueError as missing:
            pytest.skip(f"no {SYMBOL} contract for the chain: {missing}")
        opened = time.monotonic()
        async with chain:
            deadline = opened + STREAM_WAIT_SECONDS
            while not (priced.is_set() or _priced(chain.rows())) and time.monotonic() < deadline:
                with contextlib.suppress(TimeoutError):
                    await asyncio.wait_for(priced.wait(), POLL_SECONDS)
            if not _priced(chain.rows()):
                # A first window refused by the subscription limit is logged as a WARNING on
                # the asyncio stream and leaves the chain empty: the same skip covers it.
                pytest.skip(
                    f"market closed (or first window refused): no priced row within "
                    f"{STREAM_WAIT_SECONDS:.0f} s"
                )
            first_price = time.monotonic()
            while not fed.is_set() and time.monotonic() < deadline:
                with contextlib.suppress(TimeoutError):
                    await asyncio.wait_for(fed.wait(), POLL_SECONDS)
            if not fed.is_set():
                pytest.skip(_no_feed_reason(stream.reconnect_count))
            feeds = sum(1 for n in per_key.copy().values() if n >= 2)
            underlying_price = _decimal((stream.snapshot(_key(nifty_future)) or {}).get("lp"))
            rows = chain.rows()
            assert chain.exchange == EXCHANGE and chain.symbol == SYMBOL
            assert chain.expiry == expiry, f"expiry {chain.expiry} != nearest {expiry}"
            _check_window(rows, chain.strikes, chain.centre, expiry, listed, underlying_price)
            readings = _check_snapshot(chain.snapshot(), chain.strikes)
            assert chain.centre is not None
            target = _neighbour(chain.strikes, chain.centre)
            try:
                await chain.recenter(target)
            except SubscriptionLimitError as refused:
                pytest.skip(f"subscription limit refused the recentre: {refused}")
            assert chain.centre == target, f"recentre to {target} left the centre {chain.centre}"
            _check_window(chain.rows(), chain.strikes, chain.centre, expiry, listed, None)
        assert chain.closed, "the chain is not closed after its async with block"
        assert chain.rows(), "a closed chain still reads its last values"
    observe(
        flavour="async",
        expiry=str(expiry),
        strikes=[str(s) for s in chain.strikes],
        centre=str(chain.centre),
        recentred_to=str(target),
        open_seconds=round(opened - began, 3),
        first_price_seconds=round(first_price - began, 3),
        updates=len(updates),
        fed_keys=feeds,
        reconnects=stream.reconnect_count,
        **_shape(rows),
        **readings,
    )
