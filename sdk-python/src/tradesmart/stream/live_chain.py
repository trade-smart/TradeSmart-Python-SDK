"""Live option chain on the async stream (``sdk-behaviour.md`` 9.9).

The contracts come from the script master (``_chain_window.series_contracts``), the values from
the stream's merged touchline snapshots; building, reading, recentring and closing a chain send
no REST request. The chain is a holder of its keys on the stream (9.4): it subscribes only keys
no one held and unsubscribes only keys it held last.

Concurrency (one event loop): the stream's reader calls ``_feed`` synchronously for every
touchline message of a key the chain holds; ``_feed`` never awaits. Window changes (the first
window, ``recenter``, an automatic recentre) and ``close`` run one at a time under ``_op_lock``.
A window change subscribes the new keys first, then commits the window, then releases the keys
the chain no longer needs; what it holds is always read back from the stream's registry, so a
change interrupted half-way (cancelled, failed) is cleaned up by the next change or by
``close()``.
"""

from __future__ import annotations

import asyncio
import inspect
import time
from collections.abc import Callable, Sequence
from datetime import date, datetime
from decimal import Decimal
from types import TracebackType
from typing import TYPE_CHECKING, Any

from tradesmart._chain_window import (
    ChainContract,
    _listed,
    _nearest,
    recenter_target,
    select_window,
    series_contracts,
)
from tradesmart._logging import get_logger
from tradesmart._option_contracts import EXPIRY_CLOSE, _now
from tradesmart._ticks import _decimal
from tradesmart.analytics import ChainRow, OptionChainSnapshot
from tradesmart.endpoints.market import MAX_OPTION_CHAIN_COUNT
from tradesmart.enums import Exchange
from tradesmart.errors import RequestTimeoutError, SubscriptionLimitError, TradeSmartError
from tradesmart.models.base import IST, PriceInput, _parse_price, _parse_stream_price
from tradesmart.models.stream import StreamMessage, TouchlineAck, TouchlineFeed
from tradesmart.stream.protocol import InstrumentKey, format_keys

if TYPE_CHECKING:
    from tradesmart.stream.async_stream import AsyncTradeSmartStream
    from tradesmart.stream.sync_stream import TradeSmartStream

__all__ = ["RECENTER_COOLDOWN", "AsyncLiveOptionChain", "LiveOptionChain"]

_log = get_logger("stream")

#: Seconds between two automatic window changes (an automatic recentre, or a try at the first
#: window of a ``strike=None`` chain), counted from the start of the previous try, refused or not.
RECENTER_COOLDOWN = 5.0

#: The sync chain calls' ``RequestTimeoutError`` texts (``{timeout}`` filled in on use).
CHAIN_OPEN_TIMEOUT = (
    "live option chain was not created within {timeout}s; the call was cancelled and "
    "anything it subscribed is released"
)
CHAIN_RECENTER_TIMEOUT = (
    "live option chain recentre did not finish within {timeout}s; it was cancelled, and the "
    "chain keeps its old window or has the new one"
)
CHAIN_CLOSE_TIMEOUT = (
    "live option chain close did not finish within {timeout}s; the chain is closed and its "
    "keys are released in the background"
)

OnUpdate = Callable[["AsyncLiveOptionChain", ChainRow], object]
LimitSink = Callable[[SubscriptionLimitError], None]


def _stream_price(value: Any) -> Decimal | None:
    """A stream price field (the ATO placeholder is ``None``); unusable text is ``None``."""
    try:
        return _parse_stream_price(value)
    except ValueError:
        return None


def _amount(value: Any) -> Decimal | None:
    """A stream volume / open-interest field; unusable text is ``None``."""
    try:
        return _parse_price(value)
    except ValueError:
        return None


class AsyncLiveOptionChain:
    """One option series watched on an ``AsyncTradeSmartStream`` (``await stream.option_chain()``).

    ``rows()`` and ``snapshot()`` read the merged values the chain was fed (touchline and depth
    messages), each row's values and ``updated_at`` from the same tick; no REST request is
    sent, ever. ``recenter()`` moves the window (new contracts are subscribed before
    the dropped ones are released), and with ``auto_recenter=True`` the chain follows its
    underlying. ``close()`` (or leaving ``async with``) releases every key the chain holds and
    stops its callbacks; closing the stream closes its chains. A closed chain still reads its
    last values.

    ``on_update(chain, row)`` runs in the stream's receive path after a touchline message of one
    of the window's contracts: a plain function inline (keep it short), one that returns an
    awaitable as a task. Its exceptions are logged on the ``tradesmart`` logger.
    """

    def __init__(
        self,
        stream: AsyncTradeSmartStream,
        *,
        exchange: str,
        symbol: str,
        expiry: date,
        contracts: Sequence[ChainContract],
        count: int,
        underlying: str | None = None,
        auto_recenter: bool = False,
        on_update: OnUpdate | None = None,
        clock: Callable[[], float] = time.monotonic,
        on_limit: LimitSink | None = None,
    ) -> None:
        self._stream = stream
        self._exchange = exchange
        self._symbol = symbol
        self._expiry = expiry
        self._series = tuple(contracts)  # sorted by strike, then CE before PE
        self._series_keys = frozenset(c.key for c in self._series)
        self._listed = tuple(_listed([c.strike for c in self._series]))
        self._count = count
        self._underlying = underlying
        self._auto = auto_recenter
        self._on_update = on_update
        self._clock = clock
        # Receives a SubscriptionLimitError refused in the receive path (after the WARNING);
        # the sync stream sets it to pass the error to on_error (sdk-behaviour.md 9.9).
        self._on_limit = on_limit
        # The window (changed only under _op_lock, and only after its keys are held).
        self._centre: Decimal | None = None
        self._strikes: tuple[Decimal, ...] = ()
        self._contracts: tuple[ChainContract, ...] = ()
        self._by_key: dict[str, ChainContract] = {}
        # Per key: its merged values and the receive time of its last touchline message (None:
        # values the stream had when the chain acquired the key, or from a depth message), set
        # together on the stream's thread as one tuple, so a row read meanwhile (another
        # thread, another chain's inline on_update) never pairs one tick's values with another
        # tick's time. A row reads only this, not the stream. Removed when a window move
        # releases the key (acquired again, it starts anew); a closed chain keeps its last ones.
        self._fed: dict[str, tuple[dict[str, Any], datetime | None]] = {}
        self._op_lock = asyncio.Lock()
        self._move_task: asyncio.Task[None] | None = None  # the running automatic change
        self._last_try: float | None = None  # clock() when the last automatic change began
        self._callbacks: set[asyncio.Future[Any]] = set()  # running async on_update calls
        self._closed = False
        self._pending: list[asyncio.Future[Any]] = []  # tasks close() cancelled
        self._close_task: asyncio.Task[None] | None = None

    def __repr__(self) -> str:
        return (
            f"AsyncLiveOptionChain(exchange={self._exchange!r}, symbol={self._symbol!r}, "
            f"expiry={self._expiry.isoformat()}, centre={self._centre}, closed={self._closed})"
        )

    # -- read-only attributes ---------------------------------------------------------------

    @property
    def exchange(self) -> str:
        return self._exchange

    @property
    def symbol(self) -> str:
        """The script master's ``Symbol`` of the series (trimmed, upper case)."""
        return self._symbol

    @property
    def expiry(self) -> date:
        return self._expiry

    @property
    def centre(self) -> Decimal | None:
        """The pivot: the listed strike nearest to the requested centre (``None`` until known)."""
        return self._centre

    @property
    def strikes(self) -> tuple[Decimal, ...]:
        """The window's strikes, ascending (empty until the first window)."""
        return self._strikes

    @property
    def closed(self) -> bool:
        return self._closed

    # -- reading ------------------------------------------------------------------------------

    def rows(self) -> tuple[ChainRow, ...]:
        """The window's rows, sorted by strike then CE before PE (values ``None`` until known)."""
        return tuple(self._row(contract) for contract in self._contracts)

    def snapshot(self) -> OptionChainSnapshot:
        """An ``OptionChainSnapshot`` of the current values (``fetched_at``: now, IST).

        Contracts without any stream value yet are named in ``missing`` (by trading symbol,
        else token) instead of ``rows``.
        """
        rows: list[ChainRow] = []
        missing: list[str] = []
        for contract in self._contracts:
            fed = self._fed.get(contract.key)
            if fed is None:
                missing.append(contract.tradingsymbol or contract.token)
            else:
                rows.append(self._row(contract, fed))
        return OptionChainSnapshot(
            exchange=self._exchange,
            tradingsymbol=self._symbol,
            fetched_at=datetime.now(IST),
            rows=tuple(rows),
            missing=tuple(missing),
        )

    def _row(
        self,
        contract: ChainContract,
        fed: tuple[dict[str, Any], datetime | None] | None = None,
    ) -> ChainRow:
        if fed is None:
            fed = self._fed.get(contract.key, ({}, None))  # one read: values and time together
        values, updated_at = fed
        return ChainRow(
            strike=contract.strike,
            option_type=contract.option_type,
            tradingsymbol=contract.tradingsymbol,
            token=contract.token,
            last_price=_stream_price(values.get("lp")),
            open_interest=_amount(values.get("oi")),
            volume=_amount(values.get("v")),
            close=_stream_price(values.get("c")),
            bid=_stream_price(values.get("bp1")),
            ask=_stream_price(values.get("sp1")),
            previous_open_interest=_amount(values.get("poi")),
            updated_at=updated_at,
        )

    # -- recentre -----------------------------------------------------------------------------

    async def recenter(self, strike: PriceInput) -> None:
        """Move the window to ``strike`` (its nearest listed strike becomes the centre).

        It first reads the current script master (the same download, refresh and cache as the
        chain's creation) for the chain's exchange, symbol and expiry, so strikes listed since
        then are used; automatic recentres never download and keep the list read last. New
        contracts are subscribed first, dropped ones released after; contracts in both windows
        keep their values. Raises, leaving the chain unchanged: ``ValueError`` when the expiry is
        no longer listed (nothing matches), the script-master download error,
        ``SubscriptionLimitError`` over the subscription limit, and ``TradeSmartError`` once the
        chain (or its stream) is closed.
        """
        centre = _decimal(strike, "strike")
        self._ensure_open()
        async with self._op_lock:
            self._ensure_open()
            try:
                index = await self._stream._script_master_index(self._exchange)
            except Exception:
                self._ensure_open()  # closed meanwhile: that is the error to report
                self._stream._ensure_chains_allowed()
                raise
            _, contracts = series_contracts(
                index, self._exchange, self._symbol, self._expiry, _now()
            )
            self._ensure_open()
            await self._move_to(centre, contracts)

    def _ensure_open(self) -> None:
        if self._closed:
            raise TradeSmartError("live option chain is closed")

    def _held(self) -> set[str]:
        return self._stream._registry.held_by(self)

    async def _move_to(
        self, centre: Decimal, series: Sequence[ChainContract] | None = None
    ) -> None:
        """Hold the window around ``centre``, commit it, release the rest (``_op_lock`` held).

        ``series`` (a freshly read contract list) replaces the chain's list once the new
        window's keys are held; until then nothing of the chain changes.
        """
        contracts_all = self._series if series is None else tuple(series)
        listed = self._listed if series is None else tuple(_listed([c.strike for c in series]))
        strikes = select_window(listed, centre, self._count)
        pivot = listed[_nearest(listed, centre)]
        chosen = set(strikes)
        contracts = tuple(c for c in contracts_all if c.strike in chosen)
        target = [c.key for c in contracts]
        if self._underlying is not None:
            target.append(self._underlying)
        held = self._held()
        acquired = [k for k in target if k not in held]
        # Raises SubscriptionLimitError (nothing registered or sent) or TradeSmartError.
        await self._stream._chain_acquire(self, acquired)
        if self._closed:  # closed meanwhile: whoever closed it releases what it holds
            raise TradeSmartError("live option chain is closed")
        # The values the stream has for the new keys (a key held before by the client or
        # another chain gets no new acknowledgement); their messages are fed from now on.
        for key in acquired:
            if key != self._underlying:
                self._merged(key)
        if series is not None:
            self._series = contracts_all
            self._series_keys = frozenset(c.key for c in contracts_all)
            self._listed = listed
        self._centre = pivot
        self._strikes = strikes
        self._contracts = contracts
        self._by_key = {c.key: c for c in contracts}
        keep = set(target)
        dropped = sorted(k for k in self._held() if k not in keep)
        try:
            await self._stream._chain_release(self, dropped)
        finally:
            # The keys released (their feed has ended: acquired again, they start anew); a
            # release cancelled before it ran left some still held, with their values.
            still = self._held()
            for key in dropped:
                if key not in still:
                    self._fed.pop(key, None)

    async def _start(self, strike: Decimal | None) -> None:
        """Register with the stream and hold the first window (or only the underlying).

        A ``strike=None`` chain whose underlying was already held by the client or another
        chain (no new acknowledgement comes) then looks once at the price the stream has for
        it, with the usual cooldown and price filter, and waits for that first window, so
        ``rows()`` is filled when the factory returns. When this chain subscribed it, it waits
        for the acknowledgement instead: the cached price of a key held earlier may be stale.
        Raises ``TradeSmartError`` when the chain (or its stream) was closed meanwhile.
        """
        self._stream._chains[self] = None
        self._stream._chain_feeds[self] = self._feed
        sent: list[str] = []
        try:
            async with self._op_lock:
                if strike is not None:
                    await self._move_to(strike)
                elif self._underlying is not None:
                    sent = await self._stream._chain_acquire(self, [self._underlying])
            self._ensure_open()
            if strike is None and self._underlying not in sent:
                self._underlying_moved()  # held before: its current price, no new ack
                await self._first_window()
                self._ensure_open()
        except BaseException:
            try:  # the original error stays the one raised
                await asyncio.shield(self.close())
            except Exception:
                _log.exception("live option chain: cleanup after a failed start failed")
            raise

    async def _first_window(self) -> None:
        """Wait for the first window started from a known price, if one was started.

        Shielded: when the factory itself is cancelled, its clean-up (``close()``) cancels the
        move in order and releases what it held.
        """
        move = self._move_task
        if move is None:
            return
        try:
            await asyncio.shield(move)
        except asyncio.CancelledError:
            task = asyncio.current_task()
            if task is not None and task.cancelling():
                raise  # the factory itself was cancelled
            # The move was cancelled by a close: the caller reports the closed chain.

    # -- receive path (the stream's reader; never awaits) --------------------------------------

    def _feed(self, message: StreamMessage) -> None:
        """A touchline (``tk`` / ``tf``) or depth message of a key this chain holds.

        Called right after the stream merged it: the key's merged values and the receive time
        are stored together (a depth message keeps the last touchline's time).
        """
        if self._closed:
            return
        try:
            key = f"{message.raw.get('e')}|{message.raw.get('tk')}"
            if not isinstance(message, (TouchlineAck, TouchlineFeed)):
                if key in self._series_keys:
                    self._merged(key)
                return
            if key in self._series_keys:
                self._fed[key] = (self._stream.snapshot(key) or {}, datetime.now(IST))
                contract = self._by_key.get(key)
                if contract is not None:
                    self._notify(self._row(contract))
            if key == self._underlying:
                self._underlying_moved()
        except Exception:
            _log.exception("live option chain %s %s: update failed", self._exchange, self._symbol)

    def _merged(self, key: str) -> None:
        """The stream's merged values of ``key``, with the key's last touchline time (or none)."""
        values = self._stream.snapshot(key)
        if values is not None:
            fed = self._fed.get(key)
            self._fed[key] = (values, None if fed is None else fed[1])

    def _notify(self, row: ChainRow) -> None:
        callback = self._on_update
        if callback is None:
            return
        try:
            result = callback(self, row)
        except Exception:
            _log.exception("live option chain on_update callback raised")
            return
        if inspect.isawaitable(result):
            task = asyncio.ensure_future(result)
            self._callbacks.add(task)
            task.add_done_callback(self._callback_done)

    def _callback_done(self, task: asyncio.Future[Any]) -> None:
        self._callbacks.discard(task)
        if not task.cancelled() and task.exception() is not None:
            _log.error("live option chain on_update callback raised", exc_info=task.exception())

    def _underlying_price(self) -> Decimal | None:
        """The underlying's last price; ``None`` while unknown or not positive (e.g. ``0.00``)."""
        if self._underlying is None:
            return None
        values = self._stream.snapshot(self._underlying)
        price = _stream_price(values.get("lp")) if values else None
        return price if price is not None and price > 0 else None

    def _underlying_moved(self) -> None:
        """Start the first window or an automatic recentre if one is due (cooldown applies)."""
        price = self._underlying_price()
        if price is None:
            return
        if self._move_task is not None and not self._move_task.done():
            return  # one automatic change at a time; it reads the latest price itself
        if self._centre is not None and (
            not self._auto or recenter_target(self._listed, self._centre, price) is None
        ):
            return  # a window already, and no automatic recentre due
        now = self._clock()
        if self._last_try is not None and now - self._last_try < RECENTER_COOLDOWN:
            return
        self._last_try = now
        self._move_task = asyncio.get_running_loop().create_task(self._automatic_move())

    async def _automatic_move(self) -> None:
        """The first window or an automatic recentre; nothing is raised into the stream."""
        try:
            async with self._op_lock:
                if self._closed:
                    return
                price = self._underlying_price()
                if price is None:
                    return
                if self._centre is None:
                    target: Decimal | None = price
                elif self._auto:
                    target = recenter_target(self._listed, self._centre, price)
                else:
                    target = None
                if target is not None:
                    await self._move_to(target)
        except SubscriptionLimitError as exc:
            _log.warning(
                "live option chain %s %s: window not moved (old window kept): %s",
                self._exchange,
                self._symbol,
                exc,
            )
            if self._on_limit is not None:
                try:
                    self._on_limit(exc)
                except Exception:
                    _log.exception("live option chain: passing the limit error on failed")
        except TradeSmartError as exc:  # the stream closed meanwhile
            _log.debug("live option chain %s %s: %s", self._exchange, self._symbol, exc)
        except Exception:
            _log.exception("live option chain %s %s: recentre failed", self._exchange, self._symbol)

    # -- close --------------------------------------------------------------------------------

    async def close(self) -> None:
        """Release every key the chain holds and stop its callbacks. Idempotent.

        An explicit recentre in progress ends first (it raises ``TradeSmartError`` if it had not
        moved the window yet; what it subscribed is released here); an automatic one and
        running async ``on_update`` calls are cancelled (not the one this is called from) and
        given at most ``CLOSE_TIMEOUT`` (2 s) to end. If releasing the keys fails,
        that error is raised here and by every later ``close()`` call.
        """
        current = asyncio.current_task()
        if not self._closed:
            self._stop(current)
            self._close_task = asyncio.ensure_future(self._release_all())
        if self._close_task is not None:  # None: closed by the stream ending (nothing to send)
            await asyncio.shield(self._close_task)

    def _stop(self, current: asyncio.Task[Any] | None = None) -> None:
        """Mark closed, unregister the feed, cancel the chain's own tasks (sync)."""
        self._closed = True
        self._stream._chain_feeds.pop(self, None)
        self._stream._chains.pop(self, None)
        pending = [
            t
            for t in (self._move_task, *self._callbacks)
            if t is not None and t is not current and not t.done()
        ]
        for task in pending:
            task.cancel()
        self._pending = pending

    def _abandon(
        self, current: asyncio.Task[Any] | None = None, *, release: bool = True
    ) -> list[asyncio.Future[Any]]:
        """The stream is ending: stop, and drop the chain's holdings without sending ``u``.

        Returns the tasks it cancelled (the caller may wait for them, bounded). With
        ``release=False`` the holdings stay registered (the caller drops them later), so the
        ticks of keys only this chain held stay withheld from the client meanwhile.
        """
        if not self._closed:
            self._stop(current)
        if release:
            self._stream._registry.release(self, self._held())  # registry only: the socket goes
        return [t for t in self._pending if not t.done()]

    async def _release_all(self) -> None:
        from tradesmart.stream.async_stream import CLOSE_TIMEOUT  # (circular at import time)

        pending = [t for t in self._pending if not t.done()]
        if pending:  # bounded: a callback that ignores its cancellation cannot hold the close
            await asyncio.wait(pending, timeout=CLOSE_TIMEOUT)
        async with self._op_lock:  # after a recentre in progress: nothing it acquires is left
            await self._stream._chain_release(self, sorted(self._held()))

    async def __aenter__(self) -> AsyncLiveOptionChain:
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        await self.close()


def _check_arguments(
    exchange: Exchange | str,
    symbol: str,
    expiry: date | None,
    strike: PriceInput | None,
    count: int,
    underlying: InstrumentKey | None,
    auto_recenter: bool,
    on_update: OnUpdate | None,
) -> tuple[str, str, date | None, Decimal | None, str | None]:
    """The factory's argument checks (``ValueError``; nothing downloaded or subscribed)."""
    code = exchange.strip().upper() if isinstance(exchange, str) else ""
    if code not in EXPIRY_CLOSE:
        raise ValueError(
            f"exchange {exchange!r} has no options in the script master; "
            f"use one of {', '.join(sorted(EXPIRY_CLOSE))}"
        )
    if not isinstance(symbol, str) or not symbol.strip():
        raise ValueError(f"symbol must be a non-empty string, got {symbol!r}")
    if isinstance(count, bool) or not isinstance(count, int):
        raise ValueError(f"count must be a whole number from 1 to {MAX_OPTION_CHAIN_COUNT}")
    if not 1 <= count <= MAX_OPTION_CHAIN_COUNT:
        raise ValueError(f"count must be from 1 to {MAX_OPTION_CHAIN_COUNT}, got {count}")
    if auto_recenter and underlying is None:
        raise ValueError("auto_recenter needs underlying")
    if strike is None and underlying is None:
        raise ValueError("give strike, underlying or both")
    if isinstance(expiry, datetime):
        # An aware datetime is read as its IST calendar day (as the expiries are filed).
        expiry = (expiry if expiry.tzinfo is None else expiry.astimezone(IST)).date()
    elif expiry is not None and not isinstance(expiry, date):
        raise ValueError(f"expiry must be a date or None, got {expiry!r}")
    centre = None if strike is None else _decimal(strike, "strike")
    key: str | None = None
    if underlying is not None:
        if not isinstance(underlying, (str, tuple)) or (
            isinstance(underlying, tuple) and len(underlying) != 2
        ):
            raise ValueError(
                f"underlying must be one 'EXCH|TOKEN' key or (exchange, token), got {underlying!r}"
            )
        try:
            # A pair is one (exchange, token) instrument, as in subscribe_touchline.
            keys = format_keys(underlying if isinstance(underlying, str) else [underlying])
        except TradeSmartError as exc:
            raise ValueError(f"underlying {underlying!r} is not a valid instrument key") from exc
        if len(keys) != 1:
            raise ValueError(f"underlying must be one 'EXCH|TOKEN' key, got {underlying!r}")
        key = keys[0]
    if on_update is not None and not callable(on_update):
        raise TypeError("on_update must be callable")
    return code, symbol.strip().upper(), expiry, centre, key


async def open_chain(
    stream: AsyncTradeSmartStream,
    exchange: Exchange | str,
    symbol: str,
    *,
    expiry: date | None,
    strike: PriceInput | None,
    count: int,
    underlying: InstrumentKey | None,
    auto_recenter: bool,
    on_update: OnUpdate | None,
    on_limit: LimitSink | None = None,
) -> AsyncLiveOptionChain:
    """``AsyncTradeSmartStream.option_chain``: check, read the script master, then subscribe."""
    code, name, wanted, centre, key = _check_arguments(
        exchange, symbol, expiry, strike, count, underlying, auto_recenter, on_update
    )
    try:
        index = await stream._script_master_index(code)  # raises once the stream is closed
    except Exception:
        stream._ensure_chains_allowed()  # closed meanwhile: that is the error to report
        raise
    chosen, contracts = series_contracts(index, code, name, wanted, _now())
    chain = AsyncLiveOptionChain(
        stream,
        exchange=code,
        symbol=name,
        expiry=chosen,
        contracts=contracts,
        count=count,
        underlying=key,
        auto_recenter=bool(auto_recenter),
        on_update=on_update,
        clock=stream._chain_clock,
        on_limit=on_limit,
    )
    await chain._start(centre)
    return chain


SyncOnUpdate = Callable[["LiveOptionChain", ChainRow], None]


class LiveOptionChain:
    """One option series watched on a ``TradeSmartStream`` (``stream.option_chain()``).

    The blocking twin of :class:`AsyncLiveOptionChain`: the chain lives on the stream's
    thread, and ``recenter()`` and ``close()`` wait for it there (they also work inside a
    stream callback). ``rows()``, ``snapshot()`` and the attributes read the latest values
    directly; no REST request is sent, ever. ``with chain:`` calls ``close()`` on exit, and
    ``stop()`` on the stream closes its chains. A closed chain still reads its last values.

    ``on_update(chain, row)`` runs on the ``tradesmart-callbacks`` thread like every other
    stream callback, after the client's own ``on_touchline`` when the same tick also reaches
    the client; its exceptions are logged and passed to ``on_error``. The update of a contract
    the client does not hold is queued when its tick is read, so it can run before callbacks of
    earlier messages of other instruments still waiting; while the callbacks lag behind, such
    updates are merged (only the latest row of each contract is passed on). Right after the
    client unsubscribes a key a chain holds, ``on_update`` may run twice for one tick of it (once
    with the client's queued message, once as a chain-only update). A first window or
    automatic recentre refused by the subscription limit passes the ``SubscriptionLimitError``
    to ``on_error``.

    The row passed to ``on_update`` is built on the stream's thread. ``rows()`` and
    ``snapshot()`` may be called from any thread: each row's values and ``updated_at`` come
    from the same tick (a read while a tick is received gets the row before it or after it).
    """

    def __init__(self, stream: TradeSmartStream, on_update: SyncOnUpdate | None) -> None:
        self._stream = stream
        self._on_update = on_update
        self._bound: AsyncLiveOptionChain | None = None  # set on the stream's loop thread

    @property
    def _chain(self) -> AsyncLiveOptionChain:
        chain = self._bound
        if chain is None:  # never seen by user code: the factory returns it bound
            raise TradeSmartError("live option chain is not ready")
        return chain

    def __repr__(self) -> str:
        return repr(self._bound).replace("AsyncLiveOptionChain", "LiveOptionChain", 1)

    @property
    def exchange(self) -> str:
        return self._chain.exchange

    @property
    def symbol(self) -> str:
        """The script master's ``Symbol`` of the series (trimmed, upper case)."""
        return self._chain.symbol

    @property
    def expiry(self) -> date:
        return self._chain.expiry

    @property
    def centre(self) -> Decimal | None:
        """The pivot: the listed strike nearest to the requested centre (``None`` until known)."""
        return self._chain.centre

    @property
    def strikes(self) -> tuple[Decimal, ...]:
        """The window's strikes, ascending (empty until the first window)."""
        return self._chain.strikes

    @property
    def closed(self) -> bool:
        return self._chain.closed

    def rows(self) -> tuple[ChainRow, ...]:
        """The window's rows, sorted by strike then CE before PE (values ``None`` until known)."""
        return self._chain.rows()

    def snapshot(self) -> OptionChainSnapshot:
        """An ``OptionChainSnapshot`` of the current values (``fetched_at``: now, IST)."""
        return self._chain.snapshot()

    def recenter(self, strike: PriceInput) -> None:
        """Move the window to ``strike``; blocks until done. See ``AsyncLiveOptionChain.recenter``.

        Raises, leaving the chain unchanged: ``ValueError`` when the expiry is no longer
        listed, the script-master download error, ``SubscriptionLimitError`` over the
        subscription limit, and ``TradeSmartError`` once the chain (or its stream) is closed.
        ``RequestTimeoutError`` when the stream thread does not finish it in time (the
        recentre is cancelled; the chain has its old window or the new one).
        """
        chain = self._chain
        chain._ensure_open()
        self._stream._submit(
            chain.recenter,
            strike,
            timeout=self._stream._chain_timeout(),
            timeout_message=CHAIN_RECENTER_TIMEOUT,
        )

    def close(self) -> None:
        """Release every key the chain holds and stop its callbacks; blocks. Idempotent.

        Raises ``RequestTimeoutError`` when the stream thread does not confirm the release in
        time (the chain is closed all the same; its keys are released in the background).
        """
        chain = self._chain
        stream = self._stream
        if stream._stop_requested:
            return  # the stream is stopping: it closes the chain itself (no u needed)
        try:
            stream._submit(
                stream._close_chain,
                chain,
                timeout=stream._chain_timeout(),
                timeout_message=CHAIN_CLOSE_TIMEOUT,
            )
        except RequestTimeoutError:
            raise  # the stream is running but slow: say so, even though the chain is closed
        except TradeSmartError:
            if not chain.closed and not stream._stop_requested:
                raise
            # The stream has stopped (or is stopping): it closes the chain itself.

    def __enter__(self) -> LiveOptionChain:
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        self.close()
