"""Known order-refusal texts (contract ``specifications/sdk-behaviour.md`` 4.2.2).

TradeSmart sends no error codes for these refusals, so they are recognised by text, here only:
one tested list shared by every SDK (``specifications/conformance/rejection_texts.json``). Only
texts observed in TradeSmart responses are used; a marker is a specific phrase, never a single
word, because a false positive is worse than a miss.
"""

from __future__ import annotations

import string

PRICE_BAND = "price_band"

# Upper-case substrings of the observed price-band refusals:
# - ``LPP RANGE``: NSE, ``17070: The Price is out of the current LPP range.`` (production).
# - ``BEYOND LPP LIMIT``: BSE, ``SELL ORDER PRICE [...] IS BEYOND LPP LIMIT: [...]`` (production).
# - ``CHECK CIRCUIT LIMIT``: RMS, ``RED:RULE:{Check circuit limit including square off order}...``
#   (production mock sessions).
# - ``BEYOND CIRCUIT LIMITS``: exchange, ``LIMIT PRICE: ... BEYOND CIRCUIT LIMITS, UPPER CIRCUIT =
#   ...`` (UAT; an exchange text, possible on production too).
PRICE_BAND_MARKERS = (
    "LPP RANGE",
    "BEYOND LPP LIMIT",
    "CHECK CIRCUIT LIMIT",
    "BEYOND CIRCUIT LIMITS",
)

# The order calls whose price-band refusal raises ``PriceBandError``; every other call (GTT, OCO,
# iceberg, ``CancelOrder``) keeps ``OrderRejectedError``.
PRICE_BAND_ENDPOINTS = frozenset({"PlaceOrder", "PlaceMultiOrder", "ModifyOrder", "ExitSNOOrder"})

# ASCII case folding only (contract 4.2.2): ``str.upper()`` would also turn non-ASCII look-alikes
# into marker letters (the dotless ``ı`` into ``I``, the long ``ſ`` into ``S``), which another
# SDK's case mapping need not do.
_ASCII_UPPER = str.maketrans(string.ascii_lowercase, string.ascii_uppercase)


def rejection_kind(text: str | None) -> str | None:
    """The kind of an order refusal text: ``"price_band"`` when it holds an observed price-band
    marker (ASCII letter case ignored), else ``None``.

    Use it on an order-book row's rejection reason (``Order.reject_reason``) or any error
    message; ``None``, an empty string or a value that is not text is ``None``.
    """
    if not isinstance(text, str) or not text:
        return None
    upper = text.translate(_ASCII_UPPER)
    if any(marker in upper for marker in PRICE_BAND_MARKERS):
        return PRICE_BAND
    return None
