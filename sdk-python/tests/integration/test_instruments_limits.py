"""Script-master limits: download size and deadline, unpacked member size (zip bombs).

The ``limits`` constants are lowered with ``monkeypatch`` so the bodies stay small; the real
clients run sync and async against ``httpx.MockTransport`` with a streamed body.
"""

from __future__ import annotations

import asyncio
import io
import struct
import time
import zipfile
from collections.abc import AsyncIterator, Iterator
from pathlib import Path

import httpx
import pytest

import tradesmart.instruments as instruments
from tests.integration.test_instruments import SAMPLE
from tests.integration.test_script_master_freshness import Clock, past, written
from tradesmart import (
    AsyncTradeSmart,
    ClientConfig,
    RequestTimeoutError,
    ResponseParseError,
    TradeSmart,
)
from tradesmart._transport import limits

MODES = ["sync", "async"]
MEMBER = "Exchange,Token\n" + "NSE,22\n" * 200  # 1415 bytes


def deflated(text: str) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("NSE_symbols.txt", text)
    return buf.getvalue()


def declaring(content: bytes, size: int) -> bytes:
    """``content`` (one member) with its uncompressed size patched to ``size`` in both the local
    header and the central directory: the data inflates past what the zip declares."""
    data = bytearray(content)
    local = data.index(b"PK\x03\x04")
    central = data.index(b"PK\x01\x02")
    struct.pack_into("<I", data, local + 22, size)
    struct.pack_into("<I", data, central + 24, size)
    return bytes(data)


def chunked(content: bytes, size: int = 256) -> list[bytes]:
    return [content[i : i + size] for i in range(0, len(content), size)]


class Server:
    """``MockTransport`` handler serving ``content`` in chunks after ``delay`` seconds; records
    the requests."""

    def __init__(self, content: bytes, *, delay: float = 0.0) -> None:
        self.content = content
        self.delay = delay
        self.asynchronous = False
        self.requests: list[httpx.Request] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        chunks = chunked(self.content)

        def sync_body() -> Iterator[bytes]:
            time.sleep(self.delay)
            yield from chunks

        async def async_body() -> AsyncIterator[bytes]:
            await asyncio.sleep(self.delay)
            for chunk in chunks:
                yield chunk

        if self.asynchronous:
            return httpx.Response(200, content=async_body())
        return httpx.Response(200, content=sync_body())


async def download(
    mode: str, server: Server, folder: Path, *, config: ClientConfig | None = None
) -> Path:
    if mode == "sync":
        http = httpx.Client(transport=httpx.MockTransport(server))
        with TradeSmart("TEST123", access_token="t", config=config, http_client=http) as client:
            return client.download_instruments("NSE", folder)
    server.asynchronous = True
    ahttp = httpx.AsyncClient(transport=httpx.MockTransport(server))
    async with AsyncTradeSmart(
        "TEST123", access_token="t", config=config, http_client=ahttp
    ) as aclient:
        return await aclient.download_instruments("NSE", folder)


def nothing_written(folder: Path) -> bool:
    return not folder.exists() or list(folder.iterdir()) == []


def test_limit_values() -> None:
    assert limits.MAX_SCRIPT_MASTER_BYTES == 256 * 1024 * 1024
    assert limits.MAX_UNPACKED_BYTES == 512 * 1024 * 1024
    assert limits.SCRIPT_MASTER_DEADLINE == 300.0


@pytest.mark.parametrize("mode", MODES)
async def test_download_over_cap(mode: str, tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(limits, "MAX_SCRIPT_MASTER_BYTES", 200)
    content = deflated(SAMPLE * 40)
    assert len(content) > 200
    with pytest.raises(ResponseParseError) as info:
        await download(mode, Server(content), tmp_path / "out")
    assert str(info.value) == "script master download is too large (over 200 bytes)"
    assert info.value.__context__ is None or info.value.__suppress_context__
    assert nothing_written(tmp_path / "out")


@pytest.mark.parametrize("mode", MODES)
async def test_download_under_cap(mode: str, tmp_path: Path, monkeypatch) -> None:
    content = deflated(SAMPLE)
    monkeypatch.setattr(limits, "MAX_SCRIPT_MASTER_BYTES", len(content))
    path = await download(mode, Server(content), tmp_path)
    assert path.read_text(encoding="utf-8") == SAMPLE


@pytest.mark.parametrize("mode", MODES)
async def test_download_past_deadline(mode: str, tmp_path: Path, monkeypatch) -> None:
    # A deadline before the request: every download is past it after its first chunk.
    monkeypatch.setattr(limits, "SCRIPT_MASTER_DEADLINE", -1.0)
    with pytest.raises(RequestTimeoutError) as info:
        await download(mode, Server(deflated(SAMPLE)), tmp_path / "out")
    assert str(info.value) == "script_master: request timed out"
    assert nothing_written(tmp_path / "out")


@pytest.mark.parametrize("mode", MODES)
async def test_download_past_deadline_keeps_the_cached_file(
    mode: str, tmp_path: Path, monkeypatch
) -> None:
    monkeypatch.setattr(limits, "SCRIPT_MASTER_DEADLINE", -1.0)
    path = written(tmp_path / "NSE_symbols.txt", past(6, 55))  # older than the refresh
    Clock(monkeypatch, past(10, 0))
    server = Server(deflated("Exchange,Token\nNSE,1\n"))
    assert await download(mode, server, tmp_path) == path
    assert len(server.requests) == 1
    assert "If-Modified-Since" in server.requests[0].headers
    assert path.read_text(encoding="utf-8") == SAMPLE


@pytest.mark.parametrize("mode", MODES)
async def test_download_capped_by_script_master_timeout(mode: str, tmp_path: Path) -> None:
    started = time.monotonic()
    with pytest.raises(RequestTimeoutError) as info:
        await download(
            mode,
            Server(deflated(SAMPLE), delay=1.0),
            tmp_path / "out",
            config=ClientConfig(script_master_timeout=0.2),
        )
    assert str(info.value) == "script_master: request timed out"
    # async stops at the cap; sync checks after the first chunk arrives (one read wait late)
    assert time.monotonic() - started < (0.9 if mode == "async" else 1.9)
    assert nothing_written(tmp_path / "out")


async def test_async_cap_keeps_the_cached_file_on_a_recheck(tmp_path: Path, monkeypatch) -> None:
    path = written(tmp_path / "NSE_symbols.txt", past(6, 55))  # older than the refresh
    Clock(monkeypatch, past(10, 0))
    server = Server(deflated(MEMBER), delay=1.0)
    config = ClientConfig(script_master_timeout=0.2)
    assert await download("async", server, tmp_path, config=config) == path
    assert path.read_text(encoding="utf-8") == SAMPLE  # the cached file, not the slow download


def test_sync_request_timeouts_clipped_to_the_cap() -> None:
    with httpx.Client() as http:
        inst = instruments.Instruments(http, ClientConfig(script_master_timeout=2.0))
        assert (inst._timeout.connect, inst._timeout.read) == (2.0, 2.0)


@pytest.mark.parametrize("mode", MODES)
async def test_member_declared_too_large(mode: str, tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(limits, "MAX_UNPACKED_BYTES", 1000)
    with pytest.raises(ResponseParseError) as info:
        await download(mode, Server(deflated(MEMBER)), tmp_path / "out")
    assert str(info.value) == "script master zip member is too large to unpack (over 1000 bytes)"
    assert nothing_written(tmp_path / "out")


@pytest.mark.parametrize("mode", MODES)
async def test_member_inflates_past_declared_size(mode: str, tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(limits, "MAX_UNPACKED_BYTES", 1000)
    content = declaring(deflated(MEMBER), 100)  # declares 100 bytes, inflates to 1415
    with pytest.raises(ResponseParseError) as info:
        await download(mode, Server(content), tmp_path / "out")
    # Python's zipfile never inflates past the declared size: it stops there and the CRC check
    # fails, so this lying zip is refused as broken (the copy's own cap is tested below).
    assert str(info.value) == "script master response is not a valid zip file"
    assert nothing_written(tmp_path / "out")


def test_unpacking_stops_at_the_cap_whatever_the_zip_declared(monkeypatch) -> None:
    monkeypatch.setattr(limits, "MAX_UNPACKED_BYTES", 1000)
    member = io.BytesIO(b"x" * (1024 * 1024 + 1))  # more than one 1 MiB read
    with pytest.raises(ResponseParseError) as info:
        instruments._read_capped(member)
    assert str(info.value) == "script master zip member is too large to unpack (over 1000 bytes)"
    assert member.tell() == 1024 * 1024  # stopped after the first read


def test_unpacking_reads_a_member_at_the_cap(monkeypatch) -> None:
    monkeypatch.setattr(limits, "MAX_UNPACKED_BYTES", 2 * 1024 * 1024 + 1)
    data = b"y" * (2 * 1024 * 1024 + 1)  # three reads
    assert instruments._read_capped(io.BytesIO(data)) == data


@pytest.mark.parametrize("mode", MODES)
async def test_member_at_the_cap_unpacks(mode: str, tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(limits, "MAX_UNPACKED_BYTES", len(MEMBER.encode()))
    path = await download(mode, Server(deflated(MEMBER)), tmp_path)
    assert path.read_text(encoding="utf-8") == MEMBER
