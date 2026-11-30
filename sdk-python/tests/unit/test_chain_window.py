"""Live option chain window (sdk-behaviour.md 9.9): contracts, window and recentre (pure)."""

from __future__ import annotations

import json
from datetime import date, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest

from tradesmart._chain_window import (
    ChainContract,
    recenter_target,
    select_window,
    series_contracts,
)
from tradesmart._option_contracts import build_contract_index
from tradesmart.models.base import IST

VECTORS = (
    Path(__file__).resolve().parents[3] / "specifications" / "conformance" / "chain_window.json"
)
_DATA: dict[str, Any] = json.loads(VECTORS.read_text(encoding="utf-8"))


def _decimals(values: list[str]) -> tuple[Decimal, ...]:
    return tuple(Decimal(v) for v in values)


@pytest.mark.parametrize("case", _DATA["cases"], ids=lambda c: c["name"])
def test_select_window_vectors(case: dict[str, Any]) -> None:
    got = select_window(_decimals(case["strikes"]), Decimal(case["centre"]), case["count"])
    assert got == _decimals(case["expect"])


@pytest.mark.parametrize("case", _DATA["recenter_cases"], ids=lambda c: c["name"])
def test_recenter_target_vectors(case: dict[str, Any]) -> None:
    got = recenter_target(
        _decimals(case["strikes"]), Decimal(case["centre"]), Decimal(case["underlying"])
    )
    assert (got is not None) is case["expect_recenter"]
    expected = None if case["expect_centre"] is None else Decimal(case["expect_centre"])
    assert got == expected


def test_select_window_is_ascending_and_distinct() -> None:
    got = select_window(_decimals(["130", "100", "120", "110", "120"]), Decimal("115"), 5)
    assert got == _decimals(["100", "110", "120", "130"])


def test_select_window_of_no_strikes_is_empty() -> None:
    assert select_window((), Decimal("100"), 3) == ()


def test_recenter_target_of_no_strikes_is_none() -> None:
    assert recenter_target((), Decimal("100"), Decimal("500")) is None


# --------------------------------------------------------------------------- script master


def _nfo(
    ts: str,
    instrument: str,
    expiry: str,
    opt: str = "",
    strike: str = "0",
    sym: str = "NIFTY",
) -> dict[str, str]:
    return {
        "Exchange": "NFO",
        "Token": "t-" + ts,
        "LotSize": "75",
        "Symbol": sym,
        "TradingSymbol": ts,
        "Expiry": expiry,
        "Instrument": instrument,
        "OptionType": opt,
        "StrikePrice": strike,
        "TickSize": "0.05",
    }


def _bfo(
    ts: str, instrument: str, expiry: str, sym: str, opt: str = "", strike: str = "0"
) -> dict[str, str]:
    """BFO layout: the strike column is ``Strike`` (no ``StrikePrice`` key)."""
    return {
        "Exchange": "BFO",
        "Token": "t-" + ts,
        "LotSize": "20",
        "Symbol": sym,
        "TradingSymbol": ts,
        "Expiry": expiry,
        "Instrument": instrument,
        "OptionType": opt,
        "Strike": strike,
        "TickSize": "0.05",
    }


NFO_ROWS = [
    _nfo("NIFTY27NOV25C25100", "OPTIDX", "27-NOV-2025", "CE", "25100"),
    _nfo("NIFTY27NOV25P25000", "OPTIDX", "27-NOV-2025", "PE", "25000"),
    _nfo("NIFTY27NOV25C25000", "OPTIDX", "27-NOV-2025", "CE", "25000"),
    _nfo("NIFTY27NOV25FUT", "FUTIDX", "27-NOV-2025"),
    _nfo("NIFTY04DEC25C25000", "OPTIDX", "04-DEC-2025", "CE", "25000"),
    _nfo("NIFTY04DEC25P25000", "OPTIDX", "04-DEC-2025", "PE", "25000"),
    _nfo("BANKNIFTY27NOV25C56000", "OPTIDX", "27-NOV-2025", "CE", "56000", sym="BANKNIFTY"),
]

BFO_ROWS = [
    _bfo("SENSEX26N1985200CE", "OPTIDX", "19-NOV-2026", "BSXOPT", "CE", "85200"),
    _bfo("SENSEX26N1985200PE", "OPTIDX", "19-NOV-2026", "BSXOPT", "PE", "85200"),
    _bfo("SENSEX26N1985300CE", "OPTIDX", "19-NOV-2026", "BSXOPT", "CE", "85300"),
    _bfo("SENSEX26NOVFUT", "FUTIDX", "26-NOV-2026", "BSXFUT"),
]


def test_option_series_holds_option_rows_by_symbol_and_exchange_in_order() -> None:
    index = build_contract_index(NFO_ROWS + BFO_ROWS)
    nifty = index.option_series[("NIFTY", "NFO")]
    assert [r["TradingSymbol"] for r in nifty] == [
        "NIFTY27NOV25C25100",
        "NIFTY27NOV25P25000",
        "NIFTY27NOV25C25000",
        "NIFTY04DEC25C25000",
        "NIFTY04DEC25P25000",
    ]
    assert ("BSXFUT", "BFO") not in index.option_series
    assert len(index.option_series[("BSXOPT", "BFO")]) == 3


def test_option_series_key_is_trimmed_and_upper_cased() -> None:
    row = _nfo("nifty27nov25c25000", "optidx", "27-NOV-2025", "CE", "25000", sym=" nifty ")
    row["Exchange"] = " nfo "
    index = build_contract_index([row])
    assert index.option_series[("NIFTY", "NFO")] == (row,)


def test_explicit_expiry_selects_its_contracts_sorted_ce_before_pe() -> None:
    index = build_contract_index(NFO_ROWS)
    now = datetime(2025, 11, 20, 10, 0, tzinfo=IST)
    expiry, contracts = series_contracts(index, "nfo", " nifty ", date(2025, 11, 27), now)
    assert expiry == date(2025, 11, 27)
    assert [(c.strike, c.option_type, c.tradingsymbol) for c in contracts] == [
        (Decimal("25000"), "CE", "NIFTY27NOV25C25000"),
        (Decimal("25000"), "PE", "NIFTY27NOV25P25000"),
        (Decimal("25100"), "CE", "NIFTY27NOV25C25100"),
    ]
    assert contracts[0] == ChainContract(
        exchange="NFO",
        strike=Decimal("25000"),
        option_type="CE",
        tradingsymbol="NIFTY27NOV25C25000",
        token="t-NIFTY27NOV25C25000",
    )
    assert contracts[0].key == "NFO|t-NIFTY27NOV25C25000"


def test_nearest_unexpired_expiry_is_chosen() -> None:
    index = build_contract_index(NFO_ROWS)
    before_close = datetime(2025, 11, 27, 15, 29, 59, tzinfo=IST)
    after_close = datetime(2025, 11, 27, 15, 30, 0, tzinfo=IST)
    assert series_contracts(index, "NFO", "NIFTY", None, before_close)[0] == date(2025, 11, 27)
    expiry, contracts = series_contracts(index, "NFO", "NIFTY", None, after_close)
    assert expiry == date(2025, 12, 4)
    assert [c.tradingsymbol for c in contracts] == ["NIFTY04DEC25C25000", "NIFTY04DEC25P25000"]


def test_every_expiry_past_raises() -> None:
    index = build_contract_index(NFO_ROWS)
    with pytest.raises(ValueError, match="NIFTY"):
        series_contracts(index, "NFO", "NIFTY", None, datetime(2026, 1, 1, tzinfo=IST))


def test_unlisted_expiry_raises_naming_symbol_exchange_and_expiry() -> None:
    index = build_contract_index(NFO_ROWS)
    now = datetime(2025, 11, 20, 10, 0, tzinfo=IST)
    with pytest.raises(ValueError) as caught:
        series_contracts(index, "NFO", "NIFTY", date(2025, 11, 28), now)
    message = str(caught.value)
    assert "NIFTY" in message and "NFO" in message and "2025-11-28" in message


def test_unknown_symbol_lists_similar_symbols() -> None:
    index = build_contract_index(NFO_ROWS + BFO_ROWS)
    now = datetime(2026, 11, 10, 10, 0, tzinfo=IST)
    with pytest.raises(ValueError) as caught:
        series_contracts(index, "BFO", "SENSEX", None, now)
    message = str(caught.value)
    assert "SENSEX" in message and "BFO" in message and "BSXOPT" in message


def test_similar_symbols_are_same_exchange_same_letter_sorted_and_at_most_five() -> None:
    rows = [
        _nfo(f"{s}27NOV25C100", "OPTSTK", "27-NOV-2025", "CE", "100", sym=s)
        for s in ("SBIN", "SAIL", "SRF", "SIEMENS", "SUNPHARMA", "SHREECEM", "TCS")
    ]
    rows.append(_bfo("SBIN26NOVC100", "OPTSTK", "19-NOV-2026", "SAA", "CE", "100"))
    index = build_contract_index(rows)
    now = datetime(2025, 11, 20, 10, 0, tzinfo=IST)
    with pytest.raises(ValueError) as caught:
        series_contracts(index, "NFO", "sensex", None, now)
    message = str(caught.value)
    assert "SAIL, SBIN, SHREECEM, SIEMENS, SRF" in message
    assert "SUNPHARMA" not in message and "TCS" not in message and "SAA" not in message


def test_series_reads_strike_from_Strike_column_on_BFO() -> None:
    index = build_contract_index(BFO_ROWS)
    now = datetime(2026, 11, 10, 10, 0, tzinfo=IST)
    expiry, contracts = series_contracts(index, "BFO", "bsxopt", None, now)
    assert expiry == date(2026, 11, 19)
    assert [(c.strike, c.option_type) for c in contracts] == [
        (Decimal("85200"), "CE"),
        (Decimal("85200"), "PE"),
        (Decimal("85300"), "CE"),
    ]
    assert contracts[0].key == "BFO|t-SENSEX26N1985200CE"


def test_malformed_option_rows_are_skipped() -> None:
    bad_type = _nfo("NIFTY27NOV25X25200", "OPTIDX", "27-NOV-2025", "XX", "25200")
    bad_strike = _nfo("NIFTY27NOV25C25300", "OPTIDX", "27-NOV-2025", "CE", "abc")
    bad_expiry = _nfo("NIFTY27NOV25C25400", "OPTIDX", "not-a-date", "CE", "25400")
    no_token = _nfo("NIFTY27NOV25C25500", "OPTIDX", "27-NOV-2025", "CE", "25500")
    no_token["Token"] = " "
    nan_strike = _nfo("NIFTY27NOV25C25700", "OPTIDX", "27-NOV-2025", "CE", "NaN")
    no_strike = _nfo("NIFTY27NOV25C25800", "OPTIDX", "27-NOV-2025", "CE", "25800")
    del no_strike["StrikePrice"]
    malformed = [bad_type, bad_strike, bad_expiry, no_token, nan_strike, no_strike]
    index = build_contract_index(NFO_ROWS + malformed)
    now = datetime(2025, 11, 20, 10, 0, tzinfo=IST)
    _, contracts = series_contracts(index, "NFO", "NIFTY", date(2025, 11, 27), now)
    assert [c.tradingsymbol for c in contracts] == [
        "NIFTY27NOV25C25000",
        "NIFTY27NOV25P25000",
        "NIFTY27NOV25C25100",
    ]


# --------------------------------------------------------------------------- controller rulings


def test_unknown_symbol_on_bfo_points_to_bsxopt_exactly() -> None:
    index = build_contract_index(BFO_ROWS)
    now = datetime(2026, 11, 10, 10, 0, tzinfo=IST)
    with pytest.raises(ValueError) as caught:
        series_contracts(index, "BFO", "sensex", None, now)
    assert str(caught.value) == (
        'no option contracts for symbol "SENSEX" on BFO expiring the nearest unexpired expiry'
        '; no option symbol of BFO starts with "S"'
        "; on BFO the SENSEX options are filed under Symbol BSXOPT"
    )


def test_bsxopt_itself_gets_no_bsxopt_hint() -> None:
    index = build_contract_index(BFO_ROWS)
    now = datetime(2026, 11, 10, 10, 0, tzinfo=IST)
    with pytest.raises(ValueError) as caught:
        series_contracts(index, "BFO", "BSXOPT", date(2026, 11, 26), now)
    assert str(caught.value) == (
        'no option contracts for symbol "BSXOPT" on BFO expiring 2026-11-26'
        '; option symbols of BFO starting with "B": BSXOPT'
    )


def test_other_exchanges_get_no_bsxopt_hint() -> None:
    index = build_contract_index(NFO_ROWS + BFO_ROWS)
    now = datetime(2025, 11, 20, 10, 0, tzinfo=IST)
    with pytest.raises(ValueError) as caught:
        series_contracts(index, "NFO", "SENSEX", None, now)
    assert "BSXOPT" not in str(caught.value)


def test_row_with_blank_tradingsymbol_is_kept() -> None:
    row = _nfo("NIFTY27NOV25C25600", "OPTIDX", "27-NOV-2025", "CE", "25600")
    row["TradingSymbol"] = ""
    index = build_contract_index([row])
    now = datetime(2025, 11, 20, 10, 0, tzinfo=IST)
    _, contracts = series_contracts(index, "NFO", "NIFTY", None, now)
    assert [(c.strike, c.tradingsymbol, c.key) for c in contracts] == [
        (Decimal("25600"), "", "NFO|t-NIFTY27NOV25C25600")
    ]


@pytest.mark.parametrize("count", [0, -1])
def test_select_window_count_below_one_raises(count: int) -> None:
    with pytest.raises(ValueError, match="count"):
        select_window(_decimals(["100", "110"]), Decimal("100"), count)
