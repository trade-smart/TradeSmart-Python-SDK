"""The ``orders`` rate group: place, modify, cancel and exit share one client-side order limit.

Contract: ``specifications/sdk-behaviour.md`` §3.4 (TradeSmart, 2026-12-05: 600 order calls per
user per minute, modifications and cancellations included). Runs the real clients on a fake
clock (``use_time``) against a mocked HTTP transport that acknowledges every call.
"""

from __future__ import annotations

import json
from collections.abc import Iterator
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any
from urllib.parse import parse_qs

import httpx
import pytest

from tradesmart import AsyncTradeSmart, ClientConfig, OcoLeg, TradeSmart
from tradesmart._client_core import RATE_GROUPS
from tradesmart.errors import RateLimitError
from tradesmart.testing._replies import exit_ack, gtt_ack, order_ack, place_ack

_WHEN = datetime(2026, 12, 5, 5, 0, tzinfo=UTC)
_ORDER_ID = "26120500000001"
_ALERT_ID = "26120500000002"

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
_OCO: dict[str, Any] = {
    "exchange": "NSE",
    "tradingsymbol": "RELIANCE-EQ",
    "transaction_type": "BUY",
    "quantity": 1,
    "product": "CNC",
    "stop_loss": OcoLeg(trigger_value="1430", price="1440"),
    "target": OcoLeg(trigger_value="1170", price="1160"),
    "validity": "DAY",
    "alert_validity": "GTT",
}


def _reply(endpoint: str) -> dict[str, Any]:
    if endpoint == "PlaceOrder":
        return place_ack(_ORDER_ID, _WHEN)
    if endpoint in {"ModifyOrder", "CancelOrder"}:
        return order_ack(_ORDER_ID, _WHEN)
    if endpoint == "ExitSNOOrder":
        return exit_ack(_WHEN)
    if endpoint == "ModifyOCOOrder":
        return gtt_ack("OI replaced", _ALERT_ID, _WHEN)
    if endpoint in {"CancelGTTOrder", "CancelOCOOrder"}:
        return gtt_ack("OI deleted", _ALERT_ID, _WHEN)
    raise AssertionError(f"unexpected endpoint {endpoint}")


@dataclass
class Rig:
    """A client of either kind on a fake clock, with every request it sent."""

    now: float = 0.0
    sleeps: list[float] = field(default_factory=list)
    endpoints: list[str] = field(default_factory=list)
    clients: list[TradeSmart] = field(default_factory=list)

    def _answer(self, request: httpx.Request) -> httpx.Response:
        endpoint = request.url.path.rsplit("/", 1)[-1]
        self.endpoints.append(endpoint)
        assert "jData" in parse_qs(request.content.decode())
        return httpx.Response(200, content=json.dumps(_reply(endpoint)).encode())

    def _sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.now += seconds

    async def _asleep(self, seconds: float) -> None:
        self._sleep(seconds)

    def sync(self, **overrides: Any) -> TradeSmart:
        client = TradeSmart(
            "TEST01",
            access_token="synthetic-token",
            config=ClientConfig(**overrides),
            http_client=httpx.Client(transport=httpx.MockTransport(self._answer)),
        )
        client._transport.use_time(lambda: self.now, self._sleep)
        self.clients.append(client)
        return client

    def async_(self, **overrides: Any) -> AsyncTradeSmart:
        client = AsyncTradeSmart(
            "TEST01",
            access_token="synthetic-token",
            config=ClientConfig(**overrides),
            http_client=httpx.AsyncClient(transport=httpx.MockTransport(self._answer)),
        )
        client._transport.use_time(lambda: self.now, self._asleep)
        return client

    def sent(self, endpoint: str | None = None) -> int:
        return sum(1 for e in self.endpoints if endpoint is None or e == endpoint)


@pytest.fixture
def rig() -> Iterator[Rig]:
    built = Rig()
    yield built
    for client in built.clients:
        client.close()


def test_default_per_minute_is_600() -> None:
    assert ClientConfig().order_rate_limit_per_minute == 600


def test_counted_endpoints() -> None:
    assert {k for k, v in RATE_GROUPS.items() if v == "orders"} == {
        "PlaceOrder",
        "PlaceMultiOrder",
        "ModifyOrder",
        "CancelOrder",
        "ExitSNOOrder",
    }
    # the other groups are unchanged
    assert {k: v for k, v in RATE_GROUPS.items() if v != "orders"} == {
        "GetQuotes": "quotes",
        "GetQuotesMultiple": "quotes",
        "TPSeries": "tpseries",
        "GetOptionChain": "option_chain",
    }


def test_cancel_counts_per_second(rig: Rig) -> None:
    client = rig.sync(rate_limit_mode="raise")
    for _ in range(10):
        client.cancel_order(_ORDER_ID)
    with pytest.raises(RateLimitError) as caught:
        client.cancel_order(_ORDER_ID)
    assert str(caught.value) == "client-side rate limit for orders (10 per second)"
    assert caught.value.endpoint == "CancelOrder" and caught.value.http_status is None
    assert caught.value.retry_after == pytest.approx(1.0)
    assert rig.sent() == 10


def test_cancel_waits_then_sends(rig: Rig) -> None:
    client = rig.sync()  # rate_limit_mode="wait", order_rate_limit_max_wait=1.0
    for _ in range(11):
        client.cancel_order(_ORDER_ID)
    assert len(rig.sleeps) == 1 and 0.0 < rig.sleeps[0] <= 1.0
    assert rig.sent("CancelOrder") == 11


def test_modify_and_exit_count_per_minute(rig: Rig) -> None:
    client = rig.sync(rate_limit_mode="raise", order_rate_limit_per_second=30, algo_id="ALGO1")
    for i in range(600):  # 10 per second: 300 places, then 200 modifies, then 100 exits
        rig.now = i * 0.1
        if i < 300:
            client.place_order(**_PLACE)
        elif i < 500:
            client.modify_order(_ORDER_ID, **_MODIFY)
        else:
            client.exit_order(_ORDER_ID, "B")
    assert (rig.sent("PlaceOrder"), rig.sent("ModifyOrder"), rig.sent("ExitSNOOrder")) == (
        300,
        200,
        100,
    )
    rig.now = 59.95
    with pytest.raises(RateLimitError) as caught:
        client.cancel_order(_ORDER_ID)
    assert str(caught.value) == "client-side rate limit for orders (600 per minute)"
    assert caught.value.endpoint == "CancelOrder"
    assert rig.sent() == 600


@pytest.mark.parametrize("endpoint", ["cancelorder", " ModifyOrder/ ", "EXITSNOORDER"])
def test_request_escape_hatch_counts(rig: Rig, endpoint: str) -> None:
    client = rig.sync(rate_limit_mode="raise")
    for _ in range(10):
        client.request(endpoint, {"norenordno": _ORDER_ID}, state_changing=True)
    with pytest.raises(RateLimitError, match=r"for orders \(10 per second\)"):
        client.request(endpoint, {"norenordno": _ORDER_ID}, state_changing=True)
    with pytest.raises(RateLimitError):
        client.cancel_order(_ORDER_ID)  # the same window as the typed calls
    assert rig.sent() == 10


def test_gtt_and_oco_not_counted(rig: Rig) -> None:
    client = rig.sync(rate_limit_mode="raise")
    for _ in range(10):
        client.cancel_order(_ORDER_ID)
    with pytest.raises(RateLimitError):
        client.cancel_order(_ORDER_ID)
    assert client.cancel_gtt(_ALERT_ID) == _ALERT_ID
    assert client.modify_oco(_ALERT_ID, **_OCO) == _ALERT_ID
    assert client.cancel_oco(_ALERT_ID) == _ALERT_ID
    assert rig.endpoints[10:] == ["CancelGTTOrder", "ModifyOCOOrder", "CancelOCOOrder"]


async def test_async_counts_the_same(rig: Rig) -> None:
    client = rig.async_(rate_limit_mode="raise")
    try:
        for _ in range(10):
            await client.cancel_order(_ORDER_ID)
        with pytest.raises(RateLimitError) as caught:
            await client.cancel_order(_ORDER_ID)
        assert str(caught.value) == "client-side rate limit for orders (10 per second)"
        assert caught.value.endpoint == "CancelOrder" and caught.value.http_status is None
        assert rig.sent() == 10
    finally:
        await client.aclose()


async def test_async_cancel_waits_then_sends(rig: Rig) -> None:
    client = rig.async_()
    try:
        for _ in range(11):
            await client.cancel_order(_ORDER_ID)
        assert len(rig.sleeps) == 1 and 0.0 < rig.sleeps[0] <= 1.0
        assert rig.sent("CancelOrder") == 11
    finally:
        await client.aclose()
