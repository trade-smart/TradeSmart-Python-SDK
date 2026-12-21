"""Sandbox check (read-only): profile, funds, one quote and up to three live ticks.

Run it once after your first sandbox login to see that the switch, the login and the stream all
work. It places no order.

Set-up (see ``docs/sandbox.md``): get sandbox access from TradeSmart, then log in::

    python -m tradesmart login --sandbox

and run ``python examples/sandbox_check.py``. The script asks for the sandbox itself
(``ClientConfig(environment="sandbox")``), so it reads only the ``TRADESMART_SANDBOX_*``
variables or the saved sandbox login, never your production login.

Exit codes: 0 once the sandbox answered the reads and the stream connected (a quiet sandbox that
sends fewer than three ticks in 30 seconds is not a failure: the script says how many arrived);
1 on any SDK error, including no usable sandbox login; and 1 when ``NSE RELIANCE-EQ`` is not
found, on purpose: the sandbox shares production's script master, so a missing symbol means a
broken setup.
"""

from __future__ import annotations

import sys
import threading

from tradesmart import (
    ClientConfig,
    TouchlineAck,
    TouchlineFeed,
    TradeSmart,
    TradeSmartError,
    TradeSmartStream,
)

TICKS_WANTED = 3
TICK_WAIT_SECONDS = 30.0


def _fields(msg: TouchlineAck | TouchlineFeed) -> str:
    """The key and only the fields the message carries (a feed holds just what changed)."""
    parts = [str(msg.key)]
    if msg.last_price is not None:
        parts.append(f"last={msg.last_price}")
    if msg.volume is not None:
        parts.append(f"volume={msg.volume}")
    return " ".join(parts)


def main() -> int:
    try:
        client = TradeSmart.from_env(config=ClientConfig(environment="sandbox"))
    except TradeSmartError as exc:  # no sandbox login, or it expired at 06:00 IST
        print(f"No usable sandbox login, nothing was sent: {exc}", file=sys.stderr)
        return 1

    with client:
        print(f"Environment: {client.environment}")
        try:
            print(f"Profile:     {client.profile().uname}")
            print(f"Cash:        {client.margins().cash}")
            matches = client.search_instruments("RELIANCE-EQ")
            match = next(
                (m for m in matches if m.exchange == "NSE" and m.tradingsymbol == "RELIANCE-EQ"),
                None,
            )
            if match is None or match.token is None:
                print("NSE RELIANCE-EQ was not found in the sandbox.", file=sys.stderr)
                return 1
            quote = client.quote("NSE", match.token)
            print(f"RELIANCE-EQ: last price {quote.last_price}")
        except TradeSmartError as exc:  # a refusal, a network failure or a timeout
            print(f"Request failed: {exc}", file=sys.stderr)
            return 1

        ticks: list[str] = []
        errors: list[BaseException] = []
        done = threading.Event()

        def on_touchline(msg: TouchlineAck | TouchlineFeed) -> None:
            if isinstance(msg, TouchlineAck):  # the subscription's snapshot, not a tick
                print(f"Snapshot:    {_fields(msg)}")
                return
            ticks.append(_fields(msg))
            print(f"Tick {len(ticks)}:      {ticks[-1]}")
            if len(ticks) >= TICKS_WANTED:
                done.set()

        def on_error(exc: BaseException) -> None:
            errors.append(exc)
            done.set()

        stream = TradeSmartStream.from_client(  # the sandbox client's stream: sandbox WebSocket
            client, on_touchline=on_touchline, on_error=on_error
        )
        try:
            stream.start()
            stream.subscribe_touchline([f"NSE|{match.token}"])
            done.wait(TICK_WAIT_SECONDS)
        except TradeSmartError as exc:  # login rejected, network failure, timeout, ...
            print(f"Stream failed: {exc}", file=sys.stderr)
            return 1
        finally:
            stream.stop()

    if errors:
        print(f"Stream error: {errors[0]}", file=sys.stderr)
        return 1
    if len(ticks) < TICKS_WANTED:
        print(
            f"{len(ticks)} of {TICKS_WANTED} ticks arrived in {TICK_WAIT_SECONDS:.0f} s "
            "(the sandbox may be quiet; that is not a failure)."
        )
    print("Sandbox check passed.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
