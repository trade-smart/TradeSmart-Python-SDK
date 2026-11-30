"""Subscription registry, connection state and snapshot cache (no I/O)."""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from typing import Any

from tradesmart.enums import _StrEnum
from tradesmart.errors import SubscriptionLimitError
from tradesmart.stream.protocol import (
    depth_msg,
    order_updates_msg,
    position_updates_msg,
    touchline_msg,
)

MAX_SUBSCRIPTIONS = 1000


class StreamState(_StrEnum):
    DISCONNECTED = "DISCONNECTED"
    CONNECTING = "CONNECTING"
    AUTHENTICATING = "AUTHENTICATING"
    CONNECTED = "CONNECTED"
    RECONNECTING = "RECONNECTING"
    CLOSED = "CLOSED"


class SubscriptionRegistry:
    """Tracks what is subscribed so it can be restored after a reconnect.

    Touchline keys have holders (sdk-behaviour.md 9.4): the client itself (``client_touchline``,
    one holder however often it subscribes) and each live chain (``chain_holders``, key -> the
    chains holding it; a key without a chain holder has no entry). The replay and the limit use
    ``touchline``, the union of every holder's keys, each key counted once.
    """

    def __init__(self) -> None:
        self.client_touchline: set[str] = set()
        self.chain_holders: dict[str, set[object]] = {}
        self.depth: set[str] = set()
        self.orders: bool = False
        self.positions: bool = False

    @property
    def touchline(self) -> set[str]:
        """Every held touchline key (a new set: the client's keys and every chain's)."""
        return self.client_touchline.union(self.chain_holders)

    def client_holds(self, key: str) -> bool:
        """The client itself holds ``key`` (subscribed and not unsubscribed since)."""
        return key in self.client_touchline

    def delivers_to_client(self, key: str) -> bool:
        """A tick for ``key`` reaches the client's handlers.

        Withheld only when a chain holds the key and the client does not; keys no one holds
        (late ticks after a ``u``) are delivered, so a stream without chains is unchanged.
        """
        return key in self.client_touchline or key not in self.chain_holders

    def acquire(self, holder: object, keys: Iterable[str]) -> list[str]:
        """Make ``holder`` (a chain) a holder of ``keys``; returns the keys to send ``t`` for.

        Those are the keys that had no holder at all before (in order, without duplicates).
        """
        first: list[str] = []
        for key in dict.fromkeys(keys):
            if key not in self.client_touchline and key not in self.chain_holders:
                first.append(key)
            self.chain_holders.setdefault(key, set()).add(holder)
        return first

    def held_by(self, holder: object) -> set[str]:
        """The touchline keys ``holder`` (a chain) holds (a new set)."""
        return {key for key, holders in self.chain_holders.items() if holder in holders}

    def release(self, holder: object, keys: Iterable[str]) -> list[str]:
        """``holder`` lets go of ``keys``; returns the keys to send ``u`` for.

        Those are the keys it was the last holder of. Keys it does not hold are ignored.
        """
        last: list[str] = []
        for key in dict.fromkeys(keys):
            holders = self.chain_holders.get(key)
            if holders is None or holder not in holders:
                continue
            holders.discard(holder)
            if not holders:
                del self.chain_holders[key]
                if key not in self.client_touchline:
                    last.append(key)
        return last

    def ensure_capacity(
        self, touchline_add: Iterable[str] = (), depth_add: Iterable[str] = ()
    ) -> None:
        total = len(self.touchline | set(touchline_add)) + len(self.depth | set(depth_add))
        if total > MAX_SUBSCRIPTIONS:
            raise SubscriptionLimitError(
                f"Subscription limit exceeded: {total} > {MAX_SUBSCRIPTIONS} per connection"
            )

    def add_touchline(self, keys: Iterable[str]) -> None:
        """The client subscribes ``keys`` (it always sends ``t`` for every one of them)."""
        self.client_touchline.update(keys)

    def remove_client_touchline(self, keys: Iterable[str]) -> list[str]:
        """The client unsubscribes ``keys``; returns those to send ``u`` for.

        The client always stops holding them; ``u`` goes out only for keys no chain holds
        (in the order given, as the client's unsubscribe always did).
        """
        keys = list(keys)
        self.client_touchline.difference_update(keys)
        return [key for key in keys if key not in self.chain_holders]

    def remove_touchline(self, keys: Iterable[str]) -> None:
        """Same as ``remove_client_touchline``, without the result."""
        self.remove_client_touchline(keys)

    def add_depth(self, keys: Iterable[str]) -> None:
        self.depth.update(keys)

    def remove_depth(self, keys: Iterable[str]) -> None:
        self.depth.difference_update(keys)

    def restore_messages(self, uid: str) -> list[dict[str, str]]:
        """Messages that re-establish every subscription (sorted for determinism)."""
        messages: list[dict[str, str]] = []
        touchline = self.touchline
        if touchline:
            messages.append(touchline_msg(sorted(touchline)))
        if self.depth:
            messages.append(depth_msg(sorted(self.depth)))
        if self.orders:
            messages.append(order_updates_msg(uid))
        if self.positions:
            messages.append(position_updates_msg(uid))
        return messages


class SnapshotCache:
    """Latest merged state per instrument, built from ack and delta messages."""

    def __init__(self) -> None:
        self._data: dict[str, dict[str, Any]] = {}

    def update(self, msg: Mapping[str, Any]) -> None:
        exchange, token = msg.get("e"), msg.get("tk")
        if not exchange or not token:
            return
        entry = self._data.setdefault(f"{exchange}|{token}", {})
        entry.update({k: v for k, v in msg.items() if k != "t"})

    def get(self, key: str) -> dict[str, Any] | None:
        entry = self._data.get(key)
        return dict(entry) if entry is not None else None
