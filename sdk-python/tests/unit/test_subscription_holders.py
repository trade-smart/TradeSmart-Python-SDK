"""Touchline key holders in ``SubscriptionRegistry`` (sdk-behaviour.md 9.4, 9.9).

Runs every case of ``specifications/conformance/chain_holders.json`` against the registry:
the ``t`` / ``u`` keys each step makes the stream send, and the keys whose ticks still reach
the client's handlers afterwards.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from tradesmart.errors import SubscriptionLimitError
from tradesmart.models.stream import StreamMessage
from tradesmart.stream.async_stream import AsyncTradeSmartStream
from tradesmart.stream.protocol import parse_message
from tradesmart.stream.state import SnapshotCache, SubscriptionRegistry

VECTORS = (
    Path(__file__).resolve().parents[3] / "specifications" / "conformance" / "chain_holders.json"
)
CASES: list[dict[str, Any]] = json.loads(VECTORS.read_text(encoding="utf-8"))["cases"]


def _apply(reg: SubscriptionRegistry, step: dict[str, Any]) -> tuple[list[str], list[str]]:
    """Apply one vector step the way the stream does; returns the (t, u) keys it sends."""
    op, holder, keys = step["op"], step["holder"], step["keys"]
    if op == "client_sub":  # subscribe_touchline: always sends t for every key given
        reg.ensure_capacity(touchline_add=keys)
        reg.add_touchline(keys)
        return list(keys), []
    if op == "client_unsub":
        return [], reg.remove_client_touchline(keys)
    if op == "chain_acquire":
        reg.ensure_capacity(touchline_add=keys)
        return reg.acquire(holder, keys), []
    if op == "chain_release":
        return [], reg.release(holder, keys)
    raise AssertionError(f"unknown op {op!r}")


def _case_keys(case: dict[str, Any]) -> list[str]:
    return sorted({key for step in case["steps"] for key in step["keys"]})


@pytest.mark.parametrize("case", CASES, ids=[c["name"] for c in CASES])
def test_chain_holders_vector(case: dict[str, Any]) -> None:
    reg = SubscriptionRegistry()
    keys = _case_keys(case)
    for number, step in enumerate(case["steps"], 1):
        sent_t, sent_u = _apply(reg, step)
        where = f"step {number} ({step['op']} {step['holder']} {step['keys']})"
        assert sorted(sent_t) == sorted(step["expect_sent"]["t"]), where
        assert sorted(sent_u) == sorted(step["expect_sent"]["u"]), where
        delivered = [key for key in keys if reg.delivers_to_client(key)]
        assert delivered == step["expect_client_delivered"], where
    # Every case ends with its chains released: no empty holder entry is left behind, and
    # the replay holds only what the client still holds.
    assert reg.chain_holders == {}
    assert reg.touchline == reg.client_touchline


def test_vectors_file_has_the_documented_cases() -> None:
    assert len(CASES) == 9
    ops = {step["op"] for case in CASES for step in case["steps"]}
    assert ops == {"client_sub", "client_unsub", "chain_acquire", "chain_release"}


def test_touchline_is_the_read_only_union_of_every_holder() -> None:
    reg = SubscriptionRegistry()
    reg.add_touchline(["NFO|1"])
    reg.acquire("A", ["NFO|2", "NFO|1"])
    reg.acquire("B", ["NFO|3"])
    assert reg.touchline == {"NFO|1", "NFO|2", "NFO|3"}
    assert reg.client_touchline == {"NFO|1"}
    assert reg.chain_holders == {"NFO|1": {"A"}, "NFO|2": {"A"}, "NFO|3": {"B"}}
    with pytest.raises(AttributeError):
        reg.touchline = set()  # type: ignore[misc]


def test_replay_sends_each_held_key_once_sorted() -> None:
    reg = SubscriptionRegistry()
    reg.add_touchline(["NFO|3", "NFO|1"])
    reg.acquire("A", ["NFO|2", "NFO|1"])
    reg.acquire("B", ["NFO|2", "NFO|4"])
    assert reg.restore_messages("TEST123") == [{"t": "t", "k": "NFO|1#NFO|2#NFO|3#NFO|4"}]


def test_client_holds_only_its_own_keys() -> None:
    reg = SubscriptionRegistry()
    reg.add_touchline(["NFO|1"])
    reg.acquire("A", ["NFO|2"])
    assert reg.client_holds("NFO|1") and not reg.client_holds("NFO|2")
    assert not reg.client_holds("NFO|9")


def test_acquire_and_release_ignore_duplicate_keys() -> None:
    reg = SubscriptionRegistry()
    assert reg.acquire("A", ["NFO|1", "NFO|1", "NFO|2"]) == ["NFO|1", "NFO|2"]
    assert reg.release("A", ["NFO|1", "NFO|1"]) == ["NFO|1"]


def test_release_of_keys_the_holder_never_held_sends_nothing() -> None:
    reg = SubscriptionRegistry()
    reg.acquire("A", ["NFO|1"])
    assert reg.release("B", ["NFO|1", "NFO|2"]) == []
    assert reg.chain_holders == {"NFO|1": {"A"}}


def test_client_unsubscribe_of_unheld_key_still_sends_u() -> None:
    """Released behaviour: the client's unsubscribe sends u for any key no chain holds."""
    reg = SubscriptionRegistry()
    assert reg.remove_client_touchline(["NFO|7"]) == ["NFO|7"]
    reg.acquire("A", ["NFO|8"])
    assert reg.remove_client_touchline(["NFO|7", "NFO|8"]) == ["NFO|7"]
    assert reg.chain_holders == {"NFO|8": {"A"}}


def test_limit_counts_a_key_held_by_several_holders_once() -> None:
    reg = SubscriptionRegistry()
    client = [f"NFO|{i}" for i in range(999)]
    reg.add_touchline(client)
    reg.ensure_capacity(touchline_add=[*client, "NFO|5000"])  # 1000 distinct keys: fits
    reg.acquire("A", [*client, "NFO|5000"])
    with pytest.raises(SubscriptionLimitError):
        reg.ensure_capacity(touchline_add=["NFO|5001"])
    reg.ensure_capacity(touchline_add=client)  # already held: no growth


def test_limit_counts_a_chain_key_also_in_depth_twice() -> None:
    reg = SubscriptionRegistry()
    reg.acquire("A", [f"NFO|{i}" for i in range(500)])
    reg.add_depth([f"NFO|{i}" for i in range(500)])
    with pytest.raises(SubscriptionLimitError):
        reg.ensure_capacity(touchline_add=["NFO|9000"])


def test_snapshot_ignores_messages_without_a_key() -> None:
    cache = SnapshotCache()
    cache.update({"t": "tf", "lp": "1.00"})
    assert cache.get("None|None") is None


async def test_stream_holder_calls_with_no_keys_do_nothing() -> None:
    stream = AsyncTradeSmartStream("TEST123", "tok")
    await stream._chain_acquire("A", [])
    await stream._chain_release("A", [])
    assert stream._registry.touchline == set()
    assert stream._registry.chain_holders == {}


def test_touchline_message_without_a_key_still_reaches_the_client() -> None:
    stream = AsyncTradeSmartStream("TEST123", "tok")
    stream._registry.acquire("A", ["None|None"])  # never matches a message without e/tk
    fed: list[StreamMessage] = []
    stream._chain_feeds["A"] = fed.append
    stream.__aiter__()
    stream._dispatch(parse_message({"t": "tf", "lp": "1.00"}))
    assert len(stream._buffer) == 1
    assert fed == []
