"""Real clients and streams share one parsed script master per file (spec G1, G2, G5).

Every client here is a real ``TradeSmart``, ``AsyncTradeSmart`` or ``AsyncTradeSmartStream`` wired
to the offline broker (REST in memory, nothing leaves the process). Parses are counted where the
process-wide cache calls ``instruments.load``.
"""

from __future__ import annotations

import asyncio
import gc
import tracemalloc
import weakref
from collections.abc import Iterator
from datetime import date, timedelta
from pathlib import Path
from typing import Any

import pytest

import tradesmart.instruments as instruments_module
from tests.integration.test_option_contract_cache import Parses
from tradesmart import AsyncTradeSmart, SlicedOrderResult, _contract_cache
from tradesmart._option_contracts import ContractIndex, build_contract_index
from tradesmart.testing import OfflineBroker

NIFTY = "NIFTY26NOVFUT"
EXPIRY = date.today() + timedelta(days=14)
TIMEOUT = 60.0  # every wait is bounded
CLIENTS = 50
OPTION_ROWS = 20_000  # synthetic NFO master size of the memory test (plus the NIFTY future)
REAL_LOAD = instruments_module.load  # the measurement of one index is not a counted parse


@pytest.fixture
def parses(monkeypatch: pytest.MonkeyPatch) -> Parses:
    """Counts the script-master parses of the process-wide cache."""
    counter = Parses()
    monkeypatch.setattr(instruments_module, "load", counter.wrap(instruments_module.load))
    return counter


def _nifty_future(broker: OfflineBroker) -> None:
    """The NIFTY future as ``tests/integration/test_sliced_orders.py`` sets it up."""
    broker.add_instrument(
        "NFO", "35001", NIFTY, lot_size=65, instrument="FUTIDX", expiry=EXPIRY,
        underlying="NIFTY", frzqty=1801,
    )  # fmt: skip


def _order() -> dict[str, Any]:
    """Three slices (1755, 1755, 455), as in ``test_sliced_orders``."""
    return {
        "exchange": "NFO",
        "tradingsymbol": NIFTY,
        "quantity": 3965,
        "transaction_type": "BUY",
        "product": "M",
        "order_type": "LMT",
        "price": "24000.50",
        "tag": "slicer",
    }


def _complete(result: SlicedOrderResult) -> None:
    assert result.complete is True
    assert result.error is None
    assert result.slice_quantities == (1755, 1755, 455)
    assert len(result.order_ids) == 3


def _nfo_slots() -> list[_contract_cache.SlotKey]:
    return [key for key in _contract_cache._registry if key[0] == "NFO"]


def _entry(slot: _contract_cache.SlotKey) -> ContractIndex:
    """The live index the registry holds (weakly) for ``slot``."""
    entry = _contract_cache._registry[slot].entry
    assert entry is not None
    index = entry[1]()
    assert index is not None
    return index


@pytest.fixture
def broker() -> Iterator[OfflineBroker]:
    with OfflineBroker() as built:
        _nifty_future(built)
        yield built


# --- one index for the sync client, the async client and the stream ----------------------------


async def test_sync_async_and_stream_clients_share_one_index(
    broker: OfflineBroker, parses: Parses
) -> None:
    sync_client = broker.client()
    async_client = broker.async_client()
    try:
        _complete(sync_client.place_sliced_order(**_order()))
        _complete(await asyncio.wait_for(async_client.place_sliced_order(**_order()), TIMEOUT))
        async with broker.async_stream() as stream:
            from_stream = await asyncio.wait_for(stream._script_master_index("NFO"), TIMEOUT)

        from_sync = sync_client._contract_index("NFO")
        from_async = await asyncio.wait_for(async_client._contract_index("NFO"), TIMEOUT)
    finally:
        sync_client.close()
        await async_client.aclose()

    assert parses.count == 1
    assert len(_nfo_slots()) == 1
    assert from_sync is from_async is from_stream
    assert from_sync is _entry(_nfo_slots()[0])
    assert len(broker.orders) == 6  # both orders went out in full, unchanged


async def test_clients_with_different_instruments_dir_do_not_share(parses: Parses) -> None:
    with OfflineBroker() as first, OfflineBroker() as second:
        _nifty_future(first)
        _nifty_future(second)
        one, other = first.async_client(), second.async_client()
        try:
            _complete(await asyncio.wait_for(one.place_sliced_order(**_order()), TIMEOUT))
            _complete(await asyncio.wait_for(other.place_sliced_order(**_order()), TIMEOUT))
            index_one = await asyncio.wait_for(one._contract_index("NFO"), TIMEOUT)
            index_other = await asyncio.wait_for(other._contract_index("NFO"), TIMEOUT)
            folders = {one.config.instruments_dir, other.config.instruments_dir}
        finally:
            await one.aclose()
            await other.aclose()

    assert len(folders) == 2  # two brokers, two private instruments folders
    assert parses.count == 2
    slots = _nfo_slots()
    assert len(slots) == 2
    assert {str(Path(slot[1]).parent) for slot in slots} == {
        str(Path(folder).resolve()) for folder in folders if folder is not None
    }
    assert index_one is not index_other
    assert {id(_entry(slot)) for slot in slots} == {id(index_one), id(index_other)}


async def test_an_index_is_freed_when_its_last_client_is_gone(
    broker: OfflineBroker, parses: Parses
) -> None:
    """Live clients share one index; once none holds it, it is freed and a new client parses."""
    one, other = broker.async_client(), broker.async_client()
    _complete(await asyncio.wait_for(one.place_sliced_order(**_order()), TIMEOUT))
    _complete(await asyncio.wait_for(other.place_sliced_order(**_order()), TIMEOUT))
    held = weakref.ref(await asyncio.wait_for(one._contract_index("NFO"), TIMEOUT))
    assert parses.count == 1
    assert await asyncio.wait_for(other._contract_index("NFO"), TIMEOUT) is held()

    await one.aclose()
    del one
    gc.collect()
    assert held() is not None  # the other client still holds it
    await other.aclose()
    del other
    gc.collect()
    assert held() is None  # no client holds it: freed

    later = broker.async_client()
    try:
        _complete(await asyncio.wait_for(later.place_sliced_order(**_order()), TIMEOUT))
    finally:
        await later.aclose()
    assert parses.count == 2  # the new client parsed the file again
    assert len(_nfo_slots()) == 1


# --- many clients (owner, 2026-12-08) ----------------------------------------------------------


def _large_nfo_master(broker: OfflineBroker) -> None:
    """``OPTION_ROWS`` NIFTY options (CE and PE per strike) next to the NIFTY future."""
    for n in range(OPTION_ROWS // 2):
        strike = 10_000 + 5 * n
        for offset, option_type in ((0, "CE"), (1, "PE")):
            broker.add_instrument(
                "NFO", str(100_000 + 2 * n + offset), f"NIFTY26NOV26{option_type[0]}{strike}",
                lot_size=65, instrument="OPTIDX", expiry=EXPIRY, strike=strike,
                option_type=option_type, underlying="NIFTY", frzqty=1801,
            )  # fmt: skip


def _traced_growth(before: int) -> int:
    gc.collect()
    return tracemalloc.get_traced_memory()[0] - before


def _one_index_size(path: Path) -> int:
    """Traced size of one ``build_contract_index(load(path))``, kept alive while measured."""
    gc.collect()
    tracemalloc.start()
    try:
        before = tracemalloc.get_traced_memory()[0]
        index = build_contract_index(REAL_LOAD(path))
        size = _traced_growth(before)
    finally:
        tracemalloc.stop()
    assert len(index.instruments) == OPTION_ROWS + 1
    return size


async def test_fifty_async_clients_first_sliced_order_parse_once(
    broker: OfflineBroker, parses: Parses
) -> None:
    """50 clients place their first sliced order at once: one parse, one index, ~1× its memory.

    The day's script master is already on disk, as in a running service: each client's first
    call reuses the file and only reads the cache. (Fifty clients that each download the file at
    the same moment each rewrite it; with no ``Last-Modified`` from the offline broker every
    rewrite has a new modification time, so the cache rightly parses the newer file again.)
    """
    _large_nfo_master(broker)
    clients: list[AsyncTradeSmart] = [broker.async_client() for _ in range(CLIENTS)]
    try:
        path = await asyncio.wait_for(clients[0].download_instruments("NFO"), TIMEOUT)
        assert parses.count == 0 and _contract_cache._registry == {}

        gc.collect()
        tracemalloc.start()
        try:
            before = tracemalloc.get_traced_memory()[0]
            results = await asyncio.wait_for(
                asyncio.gather(*(client.place_sliced_order(**_order()) for client in clients)),
                TIMEOUT,
            )
            growth = _traced_growth(before)
        finally:
            tracemalloc.stop()
        one_index = _one_index_size(path)  # the same file, measured the same way

        for result in results:
            _complete(result)
        assert len(broker.orders) == 3 * CLIENTS
        assert growth < 1.5 * one_index, (
            f"50 clients grew {growth} bytes; one index is {one_index} bytes "
            f"(ratio {growth / one_index:.2f}, parses {parses.count})"
        )
        assert parses.count == 1
        indexes = [
            await asyncio.wait_for(client._contract_index("NFO"), TIMEOUT) for client in clients
        ]
    finally:
        for client in clients:
            await client.aclose()

    assert parses.count == 1  # the reads above reused the shared index too
    assert len(_nfo_slots()) == 1
    shared = _entry(_nfo_slots()[0])
    assert all(index is shared for index in indexes)
