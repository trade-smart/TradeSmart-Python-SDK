"""Live option chain: series contracts, strike window and recentre target (no I/O here).

Rules: ``sdk-behaviour.md`` 9.9 (Contracts, Window, Recentre); vectors:
``specifications/conformance/chain_window.json``.
"""

from __future__ import annotations

import json
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal, InvalidOperation
from os.path import commonprefix

from tradesmart._option_contracts import (
    _STRIKE_COLUMNS,
    ContractIndex,
    _parse_expiry,
    expiry_instant,
)

_SIMILAR_LIMIT = 5
_MONTHS = ("JAN", "FEB", "MAR", "APR", "MAY", "JUN", "JUL", "AUG", "SEP", "OCT", "NOV", "DEC")
_WEEKLY_MONTHS = "123456789OND"  # the month in a weekly contract's trading symbol, Jan to Dec


@dataclass(frozen=True)
class ChainContract:
    """One option contract of a chain's series (a CE or a PE at one strike)."""

    exchange: str
    strike: Decimal
    option_type: str
    tradingsymbol: str
    token: str

    @property
    def key(self) -> str:
        """The stream instrument key, ``"<exchange>|<token>"``."""
        return f"{self.exchange}|{self.token}"


def _contract(exchange: str, row: Mapping[str, str]) -> tuple[date, ChainContract] | None:
    """The row's expiry and contract, or ``None`` when the row is unusable (skipped)."""
    option_type = row.get("OptionType", "").strip().upper()
    if option_type not in ("CE", "PE"):
        return None
    token = row.get("Token", "").strip()
    if not token:
        return None
    tradingsymbol = row.get("TradingSymbol", "").strip()
    try:
        expiry = _parse_expiry(row["Expiry"])
    except (KeyError, ValueError):
        return None
    column = next((c for c in _STRIKE_COLUMNS if c in row), None)
    if column is None:
        return None
    try:
        strike = Decimal(row[column].strip())
    except InvalidOperation:
        return None
    if not strike.is_finite():
        return None
    return expiry, ChainContract(exchange, strike, option_type, tradingsymbol, token)


def common_name(row: Mapping[str, str]) -> str | None:
    """The underlying's common name (``SENSEX``) read from a BFO option row, or ``None``.

    BFO files options under a code (``Symbol`` ``BSXOPT``); the name is the ``TradingSymbol``
    without its ending, built from the row's own expiry, strike (as filed, or without the
    zeros that end its decimals: ``84000.00``) and type:
    ``26DEC84000CE`` (monthly) or ``26D2483700CE`` (weekly: month ``1``-``9``, ``O``, ``N``,
    ``D`` and a two-digit day).
    """
    tradingsymbol = row.get("TradingSymbol", "").strip().upper()
    option_type = row.get("OptionType", "").strip().upper()
    strike = next((row[c] for c in _STRIKE_COLUMNS if c in row), "").strip().upper()
    if not option_type or not strike:
        return None
    try:
        expiry = _parse_expiry(row["Expiry"])
    except (KeyError, ValueError):
        return None
    strikes = [strike]
    if "." in strike:
        strikes.append(strike.rstrip("0").rstrip("."))
    year, month = f"{expiry.year % 100:02d}", expiry.month - 1
    for day in (_MONTHS[month], f"{_WEEKLY_MONTHS[month]}{expiry.day:02d}"):
        for text in strikes:
            ending = f"{year}{day}{text}{option_type}"
            if tradingsymbol.endswith(ending):
                return tradingsymbol.removesuffix(ending) or None
    return None


def _series_name(rows: Iterable[Mapping[str, str]]) -> str | None:
    """The common name of a ``Symbol``: that of its first row that has one."""
    return next((name for row in rows if (name := common_name(row)) is not None), None)


def resolve_symbol(index: ContractIndex, exchange: str, symbol: str) -> str:
    """The option ``Symbol`` filed on ``exchange`` for ``symbol`` (both trimmed, upper case).

    ``symbol`` itself when option rows are filed under it, when ``exchange`` is not BFO or when
    nothing matches; on BFO else the one ``Symbol`` whose common name it is. A name shared by
    several raises ``ValueError`` listing them.
    """
    if exchange != "BFO" or (symbol, exchange) in index.option_series:
        return symbol
    codes = sorted(
        code
        for (code, series_exchange), rows in index.option_series.items()
        if series_exchange == exchange and _series_name(rows) == symbol
    )
    if len(codes) > 1:
        raise ValueError(
            f"symbol {json.dumps(symbol)} on {exchange} is the name of more than one underlying: "
            f"{', '.join(codes)}; pass one of these instead"
        )
    return codes[0] if codes else symbol


def _similar_on_bfo(index: ContractIndex, symbol: str) -> list[str]:
    """BFO's option ``Symbol``s as ``NAME (CODE)`` (``CODE`` without a name) whose name or code
    shares a beginning with ``symbol``: the longest shared beginning first, then by text."""
    ranked: list[tuple[int, str]] = []
    for (code, exchange), rows in index.option_series.items():
        if exchange != "BFO":
            continue
        name = _series_name(rows)
        shared = max(len(commonprefix((symbol, text))) for text in (code, name or ""))
        if shared:
            ranked.append((-shared, code if name is None else f"{name} ({code})"))
    return [label for _, label in sorted(ranked)]


def _no_match_message(index: ContractIndex, exchange: str, symbol: str, expiry: str) -> str:
    """The no-match error, with up to five similar option ``Symbol``s of ``exchange``: those
    starting with ``symbol``'s first letter, sorted; on BFO see ``_similar_on_bfo``. Same text in
    every SDK."""
    first = symbol[:1]
    if exchange == "BFO":
        similar = _similar_on_bfo(index, symbol)
    else:
        similar = sorted(
            name
            for name, series_exchange in index.option_series
            if series_exchange == exchange and first and name.startswith(first)
        )
    quoted = json.dumps(first)
    if similar:
        listed = ", ".join(similar[:_SIMILAR_LIMIT])
        hint = f"; option symbols of {exchange} starting with {quoted}: {listed}"
    else:
        hint = f"; no option symbol of {exchange} starts with {quoted}"
    return (
        f"no option contracts for symbol {json.dumps(symbol)} on {exchange} expiring {expiry}{hint}"
    )


def series_contracts(
    index: ContractIndex,
    exchange: str,
    symbol: str,
    expiry: date | None,
    now: datetime,
) -> tuple[date, tuple[ChainContract, ...]]:
    """The option contracts of one series, sorted by strike then CE before PE.

    Rows are the option rows whose ``Symbol`` equals ``symbol`` (trimmed, any case) on
    ``exchange``, or on BFO whose common name does (``resolve_symbol``); unusable rows (bad
    ``OptionType``, ``Expiry`` or strike, or a blank ``Token``)
    are skipped, never raised. ``expiry=None`` takes the nearest listed expiry whose expiry
    instant (``expiry_instant``, the exchange close) is after ``now``. No matching contract
    raises ``ValueError`` naming the symbol, exchange and expiry and listing up to five similar
    option ``Symbol``s of that exchange (``_no_match_message``). ``now`` must be timezone-aware.
    """
    exchange_key = exchange.strip().upper()
    symbol_key = symbol.strip().upper()
    filed_under = resolve_symbol(index, exchange_key, symbol_key)
    parsed = [
        found
        for row in index.option_series.get((filed_under, exchange_key), ())
        if (found := _contract(exchange_key, row)) is not None
    ]
    chosen: date | None = expiry
    if expiry is None:
        live = sorted({e for e, _ in parsed if expiry_instant(exchange_key, e) > now})
        chosen = live[0] if live else None
    contracts = [c for e, c in parsed if chosen is not None and e == chosen]
    if chosen is None or not contracts:
        wanted = "the nearest unexpired expiry" if chosen is None else chosen.isoformat()
        raise ValueError(_no_match_message(index, exchange_key, symbol_key, wanted))
    contracts.sort(key=lambda c: (c.strike, c.option_type))
    return chosen, tuple(contracts)


def _listed(strikes: Sequence[Decimal]) -> list[Decimal]:
    """The distinct strikes, ascending (equal values such as ``100`` and ``100.0`` are one)."""
    return sorted(set(strikes))


def _nearest(listed: Sequence[Decimal], price: Decimal) -> int:
    """Index of the listed strike nearest to ``price``; equally near: the lower one."""
    return min(range(len(listed)), key=lambda i: (abs(listed[i] - price), listed[i]))


def select_window(strikes: Sequence[Decimal], centre: Decimal, count: int) -> tuple[Decimal, ...]:
    """``count`` listed strikes at or below the pivot (pivot included) and ``count`` above.

    The pivot is the listed strike nearest to ``centre`` (equally near: the lower one). Strikes
    are counted in listed steps, so a gap in the listed strikes is one step; the window is
    shorter at the edges of the listed range. ``count`` below 1 raises ``ValueError``.
    """
    if isinstance(count, bool) or not isinstance(count, int) or count < 1:
        raise ValueError(f"count must be a whole number of at least 1, got {count!r}")
    listed = _listed(strikes)
    if not listed:
        return ()
    pivot = _nearest(listed, centre)
    return tuple(listed[max(0, pivot - count + 1) : pivot + count + 1])


def recenter_target(strikes: Sequence[Decimal], centre: Decimal, price: Decimal) -> Decimal | None:
    """The new pivot for ``price`` when it is at least 2 listed strikes from ``centre``, else
    ``None``.

    ``centre`` is the current pivot (a listed strike; otherwise its nearest listed strike
    stands for it); the target is the listed strike nearest to ``price`` (equally near: the
    lower one).
    """
    listed = _listed(strikes)
    if not listed:
        return None
    target = _nearest(listed, price)
    if abs(target - _nearest(listed, centre)) >= 2:
        return listed[target]
    return None
