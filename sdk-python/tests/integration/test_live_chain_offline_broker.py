"""Live option chains against the offline broker's stream server (sdk-behaviour.md 9.4, 9.9).

What the *server* sees: the touchline keys it was asked for (``t``) minus the ones it was told to
drop (``u``), per connection. Chains and the client share keys as holders, so whatever order
they close in, the server ends with exactly the client's own keys.
"""

from __future__ import annotations

import importlib.util
from pathlib import Path
from types import ModuleType

import pytest

from tests.integration.test_live_chain_async import UNDERLYING, _key, _window_keys, nifty_broker
from tests.integration.ws_server import wait_until
from tradesmart import SubscriptionLimitError
from tradesmart.stream.async_stream import AsyncTradeSmartStream
from tradesmart.testing import OfflineBroker

EXAMPLE = Path(__file__).resolve().parents[2] / "examples" / "live_option_chain.py"


def _server_keys(broker: OfflineBroker) -> set[str]:
    """The touchline keys the broker's stream server holds for the (single) connection."""
    connections = list(broker._server._connections)
    assert len(connections) == 1, f"expected one stream connection, got {len(connections)}"
    return set(connections[0].touchline)


def _record_sends(stream: AsyncTradeSmartStream) -> list[dict[str, str]]:
    """Every subscription frame the stream sends from now on (not the heartbeats).

    The offline broker's streams send a heartbeat every 0.5 s through the same path.
    """
    sent: list[dict[str, str]] = []
    send = stream._send_locked

    async def recording(message: dict[str, str]) -> None:
        if message.get("t") != "h":
            sent.append(message)
        await send(message)

    stream._send_locked = recording  # type: ignore[method-assign]
    return sent


@pytest.mark.parametrize("first", ["a", "b"])
async def test_two_chains_and_client_share_keys(first: str) -> None:
    client_keys = {_key(25050, "CE"), _key(26000, "PE"), "NSE|22"}  # one in both windows
    with nifty_broker() as broker:
        async with broker.async_stream() as stream:
            await stream.subscribe_touchline(sorted(client_keys))
            chain_a = await stream.option_chain(
                "NFO", "NIFTY", strike=25000, count=2, underlying=UNDERLYING
            )
            chain_b = await stream.option_chain(
                "NFO", "NIFTY", strike=25100, count=2, underlying=UNDERLYING
            )
            window_a = _window_keys((24950, 25000, 25050, 25100))
            window_b = _window_keys((25050, 25100, 25150, 25200))
            everything = client_keys | window_a | window_b | {UNDERLYING}
            await wait_until(lambda: _server_keys(broker) == everything)

            # The client's unsubscribe never cuts a key a chain still holds: no u is sent.
            sent = _record_sends(stream)
            await stream.unsubscribe_touchline([_key(25050, "CE")])
            client_keys.discard(_key(25050, "CE"))
            assert sent == []
            assert _server_keys(broker) == everything

            closing = [chain_a, chain_b] if first == "a" else [chain_b, chain_a]
            await closing[0].close()
            still = client_keys | (window_b if first == "a" else window_a) | {UNDERLYING}
            await wait_until(lambda: _server_keys(broker) == still)
            await closing[1].close()
            await wait_until(lambda: _server_keys(broker) == client_keys)
            assert stream._registry.touchline == client_keys
            assert stream._registry.chain_holders == {}


async def test_chain_at_subscription_limit() -> None:
    with nifty_broker() as broker:
        async with broker.async_stream() as stream:
            filler = [f"NFO|{90000 + i}" for i in range(995)]
            await stream.subscribe_touchline(filler)
            await wait_until(lambda: len(_server_keys(broker)) == 995)
            sent = _record_sends(stream)
            with pytest.raises(SubscriptionLimitError):
                await stream.option_chain("NFO", "NIFTY", strike=25000, count=2)  # 8 keys
            assert sent == []
            assert stream._registry.chain_holders == {}
            assert stream._chains == {}
            # The stream stays usable: a chain that fits (4 keys, 999 in all) is subscribed.
            chain = await stream.option_chain("NFO", "NIFTY", strike=25000, count=1)
            await wait_until(lambda: len(_server_keys(broker)) == 999)
            await chain.close()
            await wait_until(lambda: _server_keys(broker) == set(filler))


def _load_example() -> ModuleType:
    spec = importlib.util.spec_from_file_location("_example_live_option_chain", EXAMPLE)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_example_runs_offline(capsys: pytest.CaptureFixture[str]) -> None:
    module = _load_example()
    assert module.main() == 0
    out = capsys.readouterr().out
    assert "window 24900..25200" in out  # strike=25000, count=2: 2 strikes at or below, 2 above
    assert "25000 CE last=120" in out  # a row filled by a tick
    assert "pcr=1.4 rows=8 missing=0" in out  # the snapshot and its analytics
    assert "recentred on 25300" in out  # explicit recenter
    assert "followed the underlying to 24800" in out  # auto_recenter
    assert "REST requests: 0" in out
