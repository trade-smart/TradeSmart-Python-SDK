"""Watch an option chain live on the stream (offline: no account needed).

``stream.option_chain()`` takes the series' contracts from the script master and their prices,
open interest, bid and ask from touchline ticks: building, reading, recentring and closing a
chain send **no REST request**. Use it instead of calling ``option_chain_snapshot()`` in a loop
(that one-off read costs 1 + 4 x ``count`` requests, 101 at ``count=25``).

- ``watch``: a chain of ``count=2`` strikes either side of 25000 (8 contracts), plus the
  index as its underlying; ``rows()``, ``snapshot()`` (with ``pcr()``), ``recenter()``, and
  ``auto_recenter=True`` following the underlying (2 listed strikes away, at most once per 5 s).

``main()`` runs it against ``tradesmart.testing.OfflineBroker``: a loopback stream server whose
ticks the example pushes itself with ``broker.tick()``. On your account, build the stream with
``AsyncTradeSmartStream.from_env()`` (``python -m tradesmart login`` first) and open the chain
the same way, then read ``rows()`` / ``snapshot()`` as the exchange's ticks arrive; there is no
``push`` and none of the offline ``wait_for`` checks.

Run:  python live_option_chain.py
Guide: docs/option-analytics.md ("Live option chain").
"""

from __future__ import annotations

import asyncio
import sys
import time
from collections.abc import Callable
from datetime import date, timedelta
from decimal import Decimal

from tradesmart import (
    AsyncLiveOptionChain,
    AsyncTradeSmartStream,
    SubscriptionLimitError,
    TradeSmartError,
)
from tradesmart.analytics import ChainRow
from tradesmart.testing import OfflineBroker

EXCHANGE, SYMBOL = "NFO", "NIFTY"
UNDERLYING = "NSE|26000"  # the index: instrument key "EXCH|TOKEN"
STRIKES = range(24500, 25501, 100)


async def wait_for(condition: Callable[[], bool], timeout: float = 5.0) -> None:
    """Wait for something the stream delivers (ticks arrive on their own)."""
    deadline = time.monotonic() + timeout
    while not condition():
        if time.monotonic() > deadline:
            raise TimeoutError("timed out waiting for the stream")
        await asyncio.sleep(0.01)


def plain(value: Decimal | None) -> str:
    """``25000.00`` -> ``25000``, ``119.50`` -> ``119.5`` (``-`` when unknown)."""
    if value is None:
        return "-"
    text = f"{value:f}"
    return text.rstrip("0").rstrip(".") if "." in text else text


def show(row: ChainRow) -> str:
    return (
        f"{plain(row.strike)} {row.option_type} last={plain(row.last_price)} "
        f"oi={plain(row.open_interest)} bid={plain(row.bid)} ask={plain(row.ask)}"
    )


def row_of(chain: AsyncLiveOptionChain, strike: int, option_type: str) -> ChainRow:
    return next(r for r in chain.rows() if r.strike == strike and r.option_type == option_type)


async def watch(stream: AsyncTradeSmartStream, push: Callable[..., None]) -> None:
    """Open a chain, read it, move it, let it follow the underlying, close it.

    ``push(key, **fields)`` stands in for the market (the offline broker's ``tick``).
    """
    updates: list[ChainRow] = []
    chain = await stream.option_chain(
        EXCHANGE,
        SYMBOL,
        strike=25000,  # or strike=None: centre on the underlying's first price
        count=2,  # 2 listed strikes at or below the centre, 2 above; CE and PE: 8 contracts
        underlying=UNDERLYING,
        auto_recenter=True,
        on_update=lambda chain, row: updates.append(row),  # inline: keep it short
    )
    async with chain:  # close() on exit releases every key the chain holds
        first, last = plain(chain.strikes[0]), plain(chain.strikes[-1])
        print(f"{chain.symbol} {chain.expiry}: window {first}..{last}")
        # Each contract is acknowledged with its current values; ticks follow.
        await wait_for(lambda: all(row.updated_at is not None for row in chain.rows()))

        push(contract_key(25000, "CE"), last_price="120", oi="150000", bid="119.5", ask="120.5")
        push(contract_key(25000, "PE"), last_price="95", oi="210000", bid="94.5", ask="95.5")
        await wait_for(lambda: row_of(chain, 25000, "PE").last_price == Decimal(95))
        for row in chain.rows():
            if row.open_interest:  # the rows these ticks filled
                print(show(row))
        snap = chain.snapshot()  # an OptionChainSnapshot: the analytics work unchanged
        print(f"pcr={plain(snap.pcr())} rows={len(snap.rows)} missing={len(snap.missing)}")
        print(f"on_update calls: {len(updates)}")

        await chain.recenter(25300)  # new contracts subscribed first, dropped ones after
        print(f"recentred on {plain(chain.centre)}: {[plain(s) for s in chain.strikes]}")

        push(UNDERLYING, last_price="24790")  # 5 listed strikes from the centre: it follows
        await wait_for(lambda: chain.centre == Decimal(24800))
        print(f"followed the underlying to {plain(chain.centre)}")


def contract_key(strike: int, option_type: str) -> str:
    return f"{EXCHANGE}|{token_of(strike, option_type)}"


def token_of(strike: int, option_type: str) -> str:
    return str(50000 + (strike - STRIKES[0]) // 100 * 2 + (option_type == "PE"))


def add_series(broker: OfflineBroker, expiry: date) -> None:
    """The NIFTY options of one expiry and the index, in the broker's script master."""
    for strike in STRIKES:
        for option_type in ("CE", "PE"):
            broker.add_instrument(
                EXCHANGE,
                token_of(strike, option_type),
                f"{SYMBOL}{expiry:%d%b%y}{option_type[0]}{strike}".upper(),
                instrument="OPTIDX",
                expiry=expiry,
                strike=strike,
                option_type=option_type,
                underlying=SYMBOL,
                lot_size=75,
            )
    broker.add_instrument("NSE", "26000", "Nifty 50", instrument="INDEX")


async def run_offline() -> int:
    with OfflineBroker() as broker:
        add_series(broker, date.today() + timedelta(days=7))

        def push(key: str, **fields: str) -> None:
            exchange, _, token = key.partition("|")
            broker.tick(exchange, token, **fields)

        try:
            async with broker.async_stream() as stream:
                await watch(stream, push)
        except SubscriptionLimitError as exc:  # over 1000 keys on the connection
            print(f"chain not opened, nothing subscribed: {exc}", file=sys.stderr)
            return 1
        except (TradeSmartError, ValueError) as exc:  # stream failure, no such series, ...
            print(f"chain failed: {exc}", file=sys.stderr)
            return 1
        print(f"REST requests: {len(broker.requests)}")  # 0: a live chain never calls REST
    return 0


def main() -> int:
    return asyncio.run(run_offline())


if __name__ == "__main__":
    sys.exit(main())
