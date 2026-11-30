"""GetOptionChain: the fixed ``option_chain`` rate group (5 / s, 60 / min) and the ``count`` cap.

Contract: ``specifications/sdk-behaviour.md`` §2.3 and §3.4. Runs the real clients against the
offline broker on a fake clock (``use_time``), sync and async.
"""

from __future__ import annotations

import dataclasses
import inspect
from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from datetime import date
from typing import Any

import pytest

from tradesmart import AsyncTradeSmart, TradeSmart
from tradesmart._client_core import RATE_GROUPS
from tradesmart._transport.ratelimit import RATE_LIMITS
from tradesmart.config import ClientConfig
from tradesmart.endpoints.market import GET_OPTION_CHAIN, MAX_OPTION_CHAIN_COUNT
from tradesmart.errors import RateLimitError, RequestValidationError
from tradesmart.testing import OfflineBroker

Client = TradeSmart | AsyncTradeSmart

EXPIRY = date(2026, 12, 29)
SYMBOL = "NIFTY29DEC26C25000"
_CHAIN: dict[str, Any] = {"exchange": "NFO", "tradingsymbol": SYMBOL, "strike_price": 25000}


@dataclass
class Rig:
    broker: OfflineBroker
    kind: str
    now: float = 0.0
    sleeps: list[float] = field(default_factory=list)

    def client(self, **overrides: Any) -> Client:
        if self.kind == "sync":
            sync = self.broker.client(**overrides)

            def sleep(seconds: float) -> None:
                self.sleeps.append(seconds)
                self.now += seconds

            sync._transport.use_time(lambda: self.now, sleep)
            return sync
        asynchronous = self.broker.async_client(**overrides)

        async def asleep(seconds: float) -> None:
            self.sleeps.append(seconds)
            self.now += seconds

        asynchronous._transport.use_time(lambda: self.now, asleep)
        return asynchronous

    async def run(self, client: Client, method: str, *args: Any, **kwargs: Any) -> Any:
        result = getattr(client, method)(*args, **kwargs)
        if inspect.isawaitable(result):
            result = await result
        return result

    def sent(self, endpoint: str) -> int:
        return sum(1 for r in self.broker.requests if r.endpoint == endpoint)


@pytest.fixture(params=["sync", "async"])
async def rig(request: pytest.FixtureRequest) -> AsyncIterator[Rig]:
    with OfflineBroker() as broker:
        for token, strike in (("501", 24950), ("502", 25000), ("503", 25050)):
            for option_type, offset in (("CE", 0), ("PE", 100)):
                broker.add_instrument(
                    "NFO", str(int(token) + offset), f"NIFTY29DEC26{option_type[0]}{strike}",
                    lot_size=75, instrument="OPTIDX", expiry=EXPIRY, strike=strike,
                    option_type=option_type, underlying="NIFTY",
                )  # fmt: skip
        yield Rig(broker, request.param)


def test_option_chain_rate_group_is_fixed_5_per_second_60_per_minute() -> None:
    assert RATE_LIMITS["option_chain"] == ((5, 1.0), (60, 60.0))
    assert RATE_GROUPS["GetOptionChain"] == "option_chain"
    assert GET_OPTION_CHAIN.rate_group == "option_chain"
    assert MAX_OPTION_CHAIN_COUNT == 50


def test_option_chain_limit_has_no_client_config_field() -> None:
    names = {f.name for f in dataclasses.fields(ClientConfig)}
    assert not [name for name in names if "option_chain" in name or "chain" in name]


async def test_sixth_option_chain_in_one_second_raises_in_raise_mode(rig: Rig) -> None:
    client = rig.client(rate_limit_mode="raise")
    for i in range(5):
        rig.now = i * 0.1
        assert len(await rig.run(client, "option_chain", **_CHAIN, count=2)) == 6
    rig.now = 0.5
    with pytest.raises(RateLimitError) as caught:
        await rig.run(client, "option_chain", **_CHAIN, count=2)
    assert "client-side rate limit for option_chain (5 per second)" in str(caught.value)
    assert rig.sent("GetOptionChain") == 5


async def test_sixty_first_option_chain_in_one_minute_raises_in_raise_mode(rig: Rig) -> None:
    client = rig.client(rate_limit_mode="raise")
    for i in range(60):
        rig.now = i * 0.25  # 4 per second, under the second window
        await rig.run(client, "option_chain", **_CHAIN, count=1)
    rig.now = 30.0
    with pytest.raises(RateLimitError) as caught:
        await rig.run(client, "option_chain", **_CHAIN, count=1)
    assert "client-side rate limit for option_chain (60 per minute)" in str(caught.value)
    assert rig.sent("GetOptionChain") == 60


async def test_count_50_is_sent(rig: Rig) -> None:
    client = rig.client()
    await rig.run(client, "option_chain", **_CHAIN, count=MAX_OPTION_CHAIN_COUNT)
    assert [r.payload["cnt"] for r in rig.broker.requests if r.endpoint == "GetOptionChain"] == [
        "50"
    ]


@pytest.mark.parametrize("count", [0, 51])
async def test_count_outside_1_to_50_raises_before_any_request(rig: Rig, count: int) -> None:
    client = rig.client()
    with pytest.raises(RequestValidationError) as caught:
        await rig.run(client, "option_chain", **_CHAIN, count=count)
    assert [entry["loc"] for entry in caught.value.errors] == [("cnt",)]
    with pytest.raises(RequestValidationError):
        await rig.run(client, "option_chain_snapshot", **_CHAIN, count=count)
    assert rig.broker.requests == []


async def test_sixth_option_chain_in_one_second_waits_in_the_default_mode(rig: Rig) -> None:
    client = rig.client()  # rate_limit_mode="wait" (the default): sleeps, no cap
    for _ in range(6):
        await rig.run(client, "option_chain", **_CHAIN, count=1)
    assert rig.sleeps == [pytest.approx(1.0, abs=0.01)]
    assert rig.sent("GetOptionChain") == 6
