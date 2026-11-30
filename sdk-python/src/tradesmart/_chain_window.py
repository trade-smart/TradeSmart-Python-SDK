"""Live option chain: series contracts, strike window and recentre target (no I/O here).

Rules: ``sdk-behaviour.md`` 9.9 (Contracts, Window, Recentre); vectors:
``specifications/conformance/chain_window.json``.
"""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal, InvalidOperation

from tradesmart._option_contracts import (
    _STRIKE_COLUMNS,
    ContractIndex,
    _parse_expiry,
    expiry_instant,
)

_SIMILAR_LIMIT = 5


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


def _no_match_message(index: ContractIndex, exchange: str, symbol: str, expiry: str) -> str:
    """The no-match error: up to five (sorted) option ``Symbol``s of ``exchange`` starting with
    ``symbol``'s first letter, and on BFO a pointer to ``BSXOPT`` (F28: BFO files the SENSEX
    options under a ``Symbol`` that does not share their first letter). Same text as the
    JavaScript SDK."""
    first = symbol[:1]
    similar = sorted(
        name
        for name, series_exchange in index.option_series
        if series_exchange == exchange and first and name.startswith(first)
    )[:_SIMILAR_LIMIT]
    quoted = json.dumps(first)
    if similar:
        hint = f"; option symbols of {exchange} starting with {quoted}: {', '.join(similar)}"
    else:
        hint = f"; no option symbol of {exchange} starts with {quoted}"
    if exchange == "BFO" and symbol != "BSXOPT":
        hint += "; on BFO the SENSEX options are filed under Symbol BSXOPT"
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
    ``exchange``; unusable rows (bad ``OptionType``, ``Expiry`` or strike, or a blank ``Token``)
    are skipped, never raised. ``expiry=None`` takes the nearest listed expiry whose expiry
    instant (``expiry_instant``, the exchange close) is after ``now``. No matching contract
    raises ``ValueError`` naming the symbol, exchange and expiry and listing (sorted) up to five
    option ``Symbol``s of that exchange that start with the same first letter, plus a pointer to
    ``BSXOPT`` on BFO (``_no_match_message``). ``now`` must be timezone-aware.
    """
    exchange_key = exchange.strip().upper()
    symbol_key = symbol.strip().upper()
    parsed = [
        found
        for row in index.option_series.get((symbol_key, exchange_key), ())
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
