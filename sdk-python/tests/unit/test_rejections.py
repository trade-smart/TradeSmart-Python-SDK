"""Typed order refusals: ``PriceBandError`` and ``rejection_kind`` (sdk-behaviour.md 4.2.2).

A ``Not_Ok`` refusal of ``PlaceOrder``, ``PlaceMultiOrder``, ``ModifyOrder`` or ``ExitSNOOrder``
whose ``emsg`` carries an observed price-band text raises ``PriceBandError``, a subtype of
``OrderRejectedError`` (so every existing ``except OrderRejectedError`` still catches it); the
same text on any other call stays ``OrderRejectedError``. Nothing is retried: one request per
call. The shared texts are in ``specifications/conformance/rejection_texts.json``.
"""

from __future__ import annotations

import json
from collections.abc import Iterator
from typing import Any

import httpx
import pytest

from tradesmart import (
    APIError,
    AsyncTradeSmart,
    OrderRejectedError,
    PriceBandError,
    TradeSmart,
    rejection_kind,
)
from tradesmart._rejections import PRICE_BAND_ENDPOINTS, PRICE_BAND_MARKERS

NSE_LPP = "17070: The Price is out of the current LPP range."
BSE_LPP = "SELL ORDER PRICE [0.10000000] IS BEYOND LPP LIMIT: [36.00000000]"
MARGIN = "RMS:Margin Shortfall"

_PLACE: dict[str, Any] = {
    "exchange": "NSE",
    "tradingsymbol": "ITC-EQ",
    "quantity": 1,
    "transaction_type": "BUY",
    "product": "CNC",
    "order_type": "LIMIT",
    "price": "100.05",
}
_MODIFY: dict[str, Any] = {
    "exchange": "NSE",
    "tradingsymbol": "ITC-EQ",
    "quantity": 1,
    "price": "100.10",
    "order_type": "LIMIT",
    "product": "CNC",
}


class Refuser:
    """A mocked TradeSmart that answers every request ``Not_Ok`` with ``emsg``."""

    def __init__(self, emsg: str, status: int = 200) -> None:
        self.emsg = emsg
        self.status = status
        self.endpoints: list[str] = []

    def answer(self, request: httpx.Request) -> httpx.Response:
        self.endpoints.append(request.url.path.rsplit("/", 1)[-1])
        body = {"stat": "Not_Ok", "emsg": self.emsg, "request_time": "10:00:00 05-12-2026"}
        return httpx.Response(self.status, content=json.dumps(body).encode())

    def sync(self) -> TradeSmart:
        return TradeSmart(
            "TEST01",
            access_token="synthetic-token",
            http_client=httpx.Client(transport=httpx.MockTransport(self.answer)),
        )

    def async_(self) -> AsyncTradeSmart:
        return AsyncTradeSmart(
            "TEST01",
            access_token="synthetic-token",
            http_client=httpx.AsyncClient(transport=httpx.MockTransport(self.answer)),
        )


@pytest.fixture
def lpp() -> Iterator[Refuser]:
    yield Refuser(NSE_LPP)


# --- the classifier ------------------------------------------------------------------------


def test_none_and_empty_are_none() -> None:
    assert rejection_kind(None) is None
    assert rejection_kind("") is None


def test_markers_and_endpoints_are_the_contract() -> None:
    assert PRICE_BAND_MARKERS == (
        "LPP RANGE",
        "BEYOND LPP LIMIT",
        "CHECK CIRCUIT LIMIT",
        "BEYOND CIRCUIT LIMITS",
    )
    assert frozenset({"PlaceOrder", "PlaceMultiOrder", "ModifyOrder", "ExitSNOOrder"}) == (
        PRICE_BAND_ENDPOINTS
    )


def test_an_order_book_reason_is_classified() -> None:
    assert rejection_kind(BSE_LPP) == "price_band"
    assert rejection_kind(MARGIN) is None


def test_case_folding_is_ascii_only() -> None:
    """Only a-z and A-Z fold (contract 4.2.2): a non-ASCII look-alike that Unicode upper-casing
    turns into an ASCII letter (dotless i to I, long s to S) never makes a marker, so every SDK
    agrees whatever its language's case mapping."""
    assert rejection_kind("beyond lpp limit") == "price_band"
    assert rejection_kind("BEYOND LPP LıMıT") is None  # dotless i
    assert rejection_kind("beyond lpp lımıt") is None
    assert rejection_kind("BEYOND CIRCUIT LIMITſ") is None  # long s
    assert rejection_kind("ＬＰＰ RANGE") is None  # full-width LPP


def test_a_value_that_is_not_text_is_none() -> None:
    assert rejection_kind(5) is None  # type: ignore[arg-type]  # an odd row field never raises


# --- the error type ------------------------------------------------------------------------


def test_price_band_is_order_rejected() -> None:
    assert issubclass(PriceBandError, OrderRejectedError)
    assert issubclass(PriceBandError, APIError)


def test_place_order_lpp_raises_price_band(lpp: Refuser) -> None:
    with lpp.sync() as client:
        with pytest.raises(PriceBandError) as caught:
            client.place_order(**_PLACE)
        try:
            client.place_order(**_PLACE)
        except OrderRejectedError as exc:  # existing code still catches it
            assert type(exc) is PriceBandError
    error = caught.value
    assert error.emsg == NSE_LPP
    assert error.endpoint == "PlaceOrder"
    assert error.http_status == 200
    assert error.message == f"PlaceOrder failed: {NSE_LPP}"
    assert error.raw is not None and error.raw["stat"] == "Not_Ok"
    assert lpp.endpoints == ["PlaceOrder", "PlaceOrder"]  # one request per call, no retry


def test_modify_and_exit_lpp_raise_price_band() -> None:
    refuser = Refuser(BSE_LPP)
    with refuser.sync() as client:
        with pytest.raises(PriceBandError):
            client.modify_order("26120500000001", **_MODIFY)
        with pytest.raises(PriceBandError):
            client.exit_order("26120500000001", "CO")
    assert refuser.endpoints == ["ModifyOrder", "ExitSNOOrder"]


def test_place_multi_order_lpp_raises_price_band(lpp: Refuser) -> None:
    with lpp.sync() as client, pytest.raises(PriceBandError):
        client.request("PlaceMultiOrder", {"data": []}, state_changing=True, expect="list")
    assert lpp.endpoints == ["PlaceMultiOrder"]


def test_http_500_not_ok_lpp_is_still_price_band() -> None:
    refuser = Refuser(NSE_LPP, status=500)
    with refuser.sync() as client, pytest.raises(PriceBandError) as caught:
        client.place_order(**_PLACE)
    assert caught.value.http_status == 500
    assert refuser.endpoints == ["PlaceOrder"]


def test_cancel_order_lpp_stays_order_rejected(lpp: Refuser) -> None:
    with lpp.sync() as client, pytest.raises(OrderRejectedError) as caught:
        client.cancel_order("26120500000001")
    assert type(caught.value) is OrderRejectedError
    assert lpp.endpoints == ["CancelOrder"]


def test_another_refusal_stays_order_rejected() -> None:
    refuser = Refuser(MARGIN)
    with refuser.sync() as client, pytest.raises(OrderRejectedError) as caught:
        client.place_order(**_PLACE)
    assert type(caught.value) is OrderRejectedError


async def test_async_place_order_lpp_raises_price_band(lpp: Refuser) -> None:
    async with lpp.async_() as client:
        with pytest.raises(PriceBandError) as caught:
            await client.place_order(**_PLACE)
    assert isinstance(caught.value, OrderRejectedError)
    assert caught.value.emsg == NSE_LPP
    assert lpp.endpoints == ["PlaceOrder"]
