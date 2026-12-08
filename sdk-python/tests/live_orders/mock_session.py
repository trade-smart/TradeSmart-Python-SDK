"""The mock-session switch: the UAT matrix on the production server during an exchange mock session.

Owner-approved design of 2026-11-13 (the mock-session mode of the live-order matrix). On
a trading holiday the exchanges may run a mock trading session on the live production systems;
mock-session orders, fills and positions are wiped before the next trading day. Mock mode lets the
matrix run there, and only when **every** check below holds (``refusal``); otherwise the run is
refused before any API call, naming the first failed check:

1. ``TRADESMART_LIVE_MOCK_SESSION`` is a date ``YYYY-MM-DD`` equal to **today's date in IST**;
2. today is a Saturday or Sunday, or is in ``MOCK_SESSION_HOLIDAYS`` (a reviewed code change);
3. ``TRADESMART_LIVE_MOCK_CONFIRM`` is exactly ``mock session YYYY-MM-DD`` with the same date
   (typed by hand by the owner after checking the exchange notice);
4. ``TRADESMART_ENV`` is unset or ``production``;
5. the REST host is **exactly** the production host (the SDK's default ``ClientConfig().base_url``
   host; parsed, never a substring match);
6. ``TRADESMART_LIVE_ORDER_FUNDED`` is not set, to any value (funded mode never combines).

Each variable's value is stripped of surrounding whitespace only; nothing else is normalised
(case, inner spaces and other date formats refuse). The matrix gate adds the usual order opt-ins
and the account match. The date and phrase are checked again before every state-changing call
(``MatrixSession.mock_refusal``): a run that crosses midnight IST stops placing.

AMO and GTT never run in a mock session (``NO_AMO_GTT``) unless the owner switches that family
on for the run (design §9 G1-G4, 2026-11-28), each with its own switch on top of all of the
above: ``TRADESMART_LIVE_MOCK_GTT`` exactly ``gtt in mock session YYYY-MM-DD``
(``gtt_switch_on``) and ``TRADESMART_LIVE_MOCK_AMO`` exactly ``amo in mock session YYYY-MM-DD``
(``amo_switch_on``), with today's IST date (exact text, nothing stripped, letter case kept), and
then only the far cases (``MOCK_GTT_CASES``: no GTT is made to fire; ``MOCK_AMO_CASES``: far
LIMIT DAY AMOs, never MARKET; the rest ``MOCK_GTT_FAR_ONLY`` / ``MOCK_AMO_FAR_ONLY``). Neither
opens the other family or OCO. OCO (owner decisions 2026-11-20
E3-E5) runs only behind the owner's own switch on top of all of the above:
``TRADESMART_LIVE_MOCK_OCO`` exactly ``oco in mock session YYYY-MM-DD`` with today's IST date
(``oco_switch_on``; exact text, nothing stripped), and then only the far cases
(``MOCK_OCO_CASES``); otherwise ``NO_OCO``; it opens neither GTT nor AMO.

The owner's order-rate switch (design §9 R1, 2026-11-28), mock mode only:
``TRADESMART_LIVE_MOCK_ORDER_RATE`` exactly ``<N> orders per minute in mock session YYYY-MM-DD``
with today's IST date and N a plain integer from 10 to 600 (``rate_switch``; exact text, nothing
stripped) makes the run's clients use ``order_rate_limit_per_minute=N``, paces every order call
of the matrix at ``N * 9 // 10`` a minute and speeds the order calls up to
``order_pacer.order_calls_per_second(N, switched=True)`` a second (at most 9). Unset: the default
600 (``DEFAULT_ORDER_RATE``, TradeSmart's limit since 2026-12-05, modify and cancel included),
540 order calls a minute, and the per-second pace of today (6 order calls, 9 places a second):
the default never makes the matrix faster per second (order rate 600 design §5.3). Set outside
mock mode, or to any other text, refuses the run before any API call (``rate_refusal``).
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from datetime import date

from tests.live_orders import safety
from tradesmart import ClientConfig

SESSION_ENV = "TRADESMART_LIVE_MOCK_SESSION"
CONFIRM_ENV = "TRADESMART_LIVE_MOCK_CONFIRM"
ENVIRONMENT = "production-mock"  # ``environment`` of the run file and every record
PHRASE = "mock session {day}"
# Weekday trading holidays with an exchange mock session (adding one is a reviewed code change).
MOCK_SESSION_HOLIDAYS: frozenset[date] = frozenset()
# The production REST host: the SDK's own default (no user info, plain ASCII; else ``None``).
PRODUCTION_HOST: str | None = safety._rest_host(ClientConfig().base_url)
# The ask of the mock-session limits preflight (``safety.limits_preflight``).
LIMITS_ASK = "ask the RMS team to raise the mock account's limits for the session"
# Why the AMO and GTT families skip, and the wrappers refuse ``amo=True`` and every GTT write, in
# mock mode: the exchanges wipe mock orders, but stored AMOs and GTTs outlive the session.
NO_AMO_GTT = "AMO and GTT are not sent in a mock session: they are stored past it"
# The owner's OCO switch (design 2026-11-20 E3): the OCO family runs in a mock session only when
# ``TRADESMART_LIVE_MOCK_OCO`` is exactly this phrase with today's IST date (``oco_switch_on``).
OCO_ENV = "TRADESMART_LIVE_MOCK_OCO"
OCO_PHRASE = "oco in mock session {day}"
NO_OCO = (
    f"OCO is not sent in a mock session unless the owner's switch {OCO_ENV} is exactly "
    "'oco in mock session <today's IST date>'"
)
# E5: with the switch only the far cases run (no OCO is made to fire on the production host).
MOCK_OCO_CASES: frozenset[str] = frozenset({"oco-far-buy", "oco-far-sell", "oco-far-sl-lmt"})
# The owner's GTT and AMO switches (design §9 G1): each family runs in a mock session only when
# its variable is exactly its phrase with today's IST date (``gtt_switch_on``, ``amo_switch_on``).
GTT_ENV = "TRADESMART_LIVE_MOCK_GTT"
GTT_PHRASE = "gtt in mock session {day}"
AMO_ENV = "TRADESMART_LIVE_MOCK_AMO"
AMO_PHRASE = "amo in mock session {day}"
# G2, GTT: only the far GTT (``cases_gtt.FAR``: ``LTP_A_O`` at 3 x the last price, its order a
# LIMIT BUY far below the market, alert validity DAY) can never fire; the GTT placed to fire at
# once (``cases_gtt.FIRES``) and any new case skip (``MOCK_GTT_FAR_ONLY``).
MOCK_GTT_CASES: frozenset[str] = frozenset({"gtt-nse-b-cnc-lmt-day-buy"})
MOCK_GTT_FAR_ONLY = (
    "no GTT is made to fire in a mock session (mock-session design §9 G2): with the owner's GTT "
    "switch only the far GTT runs"
)
# G2, AMO: only far-priced LIMIT DAY AMOs (12 % from the last price, at least 10 %: a leaked one
# cannot fill at the open), judged ``record`` (G4). Not the stop, the immediate-or-cancel one,
# the BFO cases (they hang on the AMO canary, a ``pass`` verdict) or the inside-hours probe
# (``MOCK_AMO_FAR_ONLY``).
MOCK_AMO_CASES: frozenset[str] = frozenset(
    {
        "amo-nse-b-mis-lmt-day-buy",
        "amo-nse-b-mis-lmt-day-sell",
        "amo-nfo-nifty-f-nrml-lmt-day-buy",
        "amo-nfo-nifty-f-nrml-lmt-day-sell",
        "amo-mcx-crudeoil-f-nrml-lmt-day-buy",
        "amo-mcx-crudeoil-f-nrml-lmt-day-sell",
        "amo-nse-b-cnc-lmt-day-buy",
    }
)
MOCK_AMO_FAR_ONLY = (
    "only far-priced LIMIT DAY AMOs are sent in a mock session (mock-session design §9 G2): "
    "with the owner's AMO switch this case is skipped"
)
# The owner's order-rate switch (design §9 R1): ``rate_switch`` / ``rate_refusal``.
RATE_ENV = "TRADESMART_LIVE_MOCK_ORDER_RATE"
RATE_PHRASE = "{rate} orders per minute in mock session {day}"
# The run's order rate without the switch: TradeSmart's per-user limit since 2026-12-05 (place,
# modify, cancel and exit counted; order rate 600 design §5.3). A constant, not the installed
# SDK's default: every run's clients are built with it (``gate.order_rate``).
DEFAULT_ORDER_RATE = 600
MAX_ORDER_RATE = 600  # the SDK's own ceiling and the limit TradeSmart stated
# The SDKs require the per-minute limit to be at least the per-second one (10): 1-9 refuse.
MIN_ORDER_RATE = 10
_RATE = re.compile(
    r"([1-9][0-9]{0,2}) orders per minute in mock session ([0-9]{4}-[0-9]{2}-[0-9]{2})"
)
_DATE = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}")
_WEEKEND = (5, 6)  # Saturday, Sunday (``date.weekday``)


def requested(environ: Mapping[str, str]) -> bool:
    """Whether any part of the switch is present (any value, even blank): the run is then a
    mock-session run, or refused; never a UAT or plain production run."""
    return SESSION_ENV in environ or CONFIRM_ENV in environ


def switch_date(environ: Mapping[str, str]) -> date | None:
    """The date of ``TRADESMART_LIVE_MOCK_SESSION`` (surrounding whitespace stripped), or
    ``None`` when it is missing or not exactly ``YYYY-MM-DD`` (ASCII digits) of a real date."""
    text = environ.get(SESSION_ENV)
    if text is None:
        return None
    text = text.strip()
    if not _DATE.fullmatch(text):
        return None
    try:
        return date.fromisoformat(text)
    except ValueError:
        return None


def refusal(environ: Mapping[str, str], today_ist: date, base_url: str) -> str | None:
    """``None`` when mock mode is allowed for ``today_ist`` (today's date in IST) against the
    REST ``base_url``; otherwise the first failed check, named."""
    day = switch_date(environ)
    if day is None:
        return (
            f"mock session: {SESSION_ENV} must be the session date as YYYY-MM-DD; refusing to "
            "place orders"
        )
    if day != today_ist:
        return (
            f"mock session: {SESSION_ENV}={day.isoformat()} is not today in IST "
            f"({today_ist.isoformat()}); refusing to place orders"
        )
    if today_ist.weekday() not in _WEEKEND and today_ist not in MOCK_SESSION_HOLIDAYS:
        return (
            f"mock session: today ({today_ist.isoformat()}) is a weekday not in "
            "MOCK_SESSION_HOLIDAYS: never on a normal trading day; refusing to place orders"
        )
    phrase = environ.get(CONFIRM_ENV)
    expected = PHRASE.format(day=day.isoformat())
    if phrase is None or phrase.strip() != expected:
        return f"mock session: {CONFIRM_ENV} must be exactly '{expected}'; refusing to place orders"
    name = environ.get("TRADESMART_ENV")
    if name is not None and name.strip() != "production":
        return (
            f"mock session: TRADESMART_ENV must be unset or production (it is {name.strip()!r}); "
            "refusing to place orders"
        )
    if PRODUCTION_HOST is None or safety._rest_host(base_url) != PRODUCTION_HOST:
        return (
            f"mock session: the REST host must be exactly the production host {PRODUCTION_HOST}; "
            "refusing to place orders"
        )
    if safety.FUNDED_ENV in environ:
        return (
            f"mock session: {safety.FUNDED_ENV} is set (to any value): funded mode and mock mode "
            "never combine; refusing to place orders"
        )
    return None


def mode(environ: Mapping[str, str], today_ist: date, base_url: str) -> bool:
    """Mock mode holds: the switch is present and every check passes."""
    return requested(environ) and refusal(environ, today_ist, base_url) is None


def oco_switch_on(environ: Mapping[str, str], today: date) -> bool:
    """The owner's OCO switch for ``today`` (today's IST date): ``TRADESMART_LIVE_MOCK_OCO`` is
    exactly ``oco in mock session YYYY-MM-DD`` with that date. Exact text: nothing is stripped or
    case-folded, so a missing value, another day's date, an extra space or another letter case
    is off (never fuzzy-matched). It opens the far OCO cases only, on top of every check of
    ``refusal`` (``mode``), and never AMO or GTT."""
    return environ.get(OCO_ENV) == OCO_PHRASE.format(day=today.isoformat())


def gtt_switch_on(environ: Mapping[str, str], today: date) -> bool:
    """The owner's GTT switch for ``today`` (today's IST date): ``TRADESMART_LIVE_MOCK_GTT`` is
    exactly ``gtt in mock session YYYY-MM-DD`` with that date (exact text, as ``oco_switch_on``).
    It opens the far GTT case only (``MOCK_GTT_CASES``), never AMO or OCO."""
    return environ.get(GTT_ENV) == GTT_PHRASE.format(day=today.isoformat())


def amo_switch_on(environ: Mapping[str, str], today: date) -> bool:
    """The owner's AMO switch for ``today`` (today's IST date): ``TRADESMART_LIVE_MOCK_AMO`` is
    exactly ``amo in mock session YYYY-MM-DD`` with that date (exact text, as ``oco_switch_on``).
    It opens the far LIMIT AMO cases only (``MOCK_AMO_CASES``), never GTT or OCO."""
    return environ.get(AMO_ENV) == AMO_PHRASE.format(day=today.isoformat())


def family_switch_refusal(
    environ: Mapping[str, str], today: date, *, gtt: bool, amo: bool
) -> str | None:
    """Why a family switch that was on when the run opened (``gtt`` / ``amo``) no longer holds
    for ``today`` (the re-check before every place and modify), else ``None``."""
    checks = ((gtt, GTT_ENV, GTT_PHRASE, gtt_switch_on), (amo, AMO_ENV, AMO_PHRASE, amo_switch_on))
    for on, name, phrase, holds in checks:
        if on and not holds(environ, today):
            expected = phrase.format(day=today.isoformat())
            return f"mock session: {name} must be exactly '{expected}'; refusing to place orders"
    return None


def is_order_rate(value: object) -> bool:
    """Whether ``value`` is a run's order rate: an ``int`` (never a ``bool``) from 10 to 600
    (``MIN_ORDER_RATE``-``MAX_ORDER_RATE``). The one check of the switch, the session and the
    driver's ``order_rate``."""
    return (
        isinstance(value, int)
        and not isinstance(value, bool)
        and MIN_ORDER_RATE <= value <= MAX_ORDER_RATE
    )


def rate_switch(environ: Mapping[str, str], today: date) -> int | None:
    """The owner's order rate for ``today`` (today's IST date): N when
    ``TRADESMART_LIVE_MOCK_ORDER_RATE`` is exactly ``<N> orders per minute in mock session
    YYYY-MM-DD`` with that date and N a plain integer from 10 to 600 (ASCII digits, no sign, no
    leading zero, no decimals); ``None`` when it is missing or anything else (exact text: nothing
    is stripped or case-folded). It is for mock mode only (``rate_refusal``)."""
    text = environ.get(RATE_ENV)
    if text is None:
        return None
    match = _RATE.fullmatch(text)
    if match is None or match.group(2) != today.isoformat():
        return None
    rate = int(match.group(1))
    return rate if is_order_rate(rate) else None


def rate_refusal(environ: Mapping[str, str], today: date, *, mock: bool) -> str | None:
    """Why the order-rate switch refuses the run (``None``: unset, or exactly on in ``mock``
    mode for ``today``): set in any other mode (UAT, production without the mock switch), or
    set to anything but the exact phrase with today's IST date and N from 10 to 600, or set
    together with ``TRADESMART_LIVE_MOCK_GTT`` or ``TRADESMART_LIVE_MOCK_AMO`` (any value;
    §9 R2)."""
    if RATE_ENV not in environ:
        return None
    if not mock:
        return (
            f"{RATE_ENV} is set: the order-rate switch is for a mock session only (the "
            "mock-session switch is not on); unset it; refusing to place orders"
        )
    if rate_switch(environ, today) is None:
        expected = RATE_PHRASE.format(rate="<N>", day=today.isoformat())
        return (
            f"mock session: {RATE_ENV} must be exactly '{expected}' with N a plain integer from "
            f"{MIN_ORDER_RATE} to {MAX_ORDER_RATE}; refusing to place orders"
        )
    # Design §9 R2: never with the GTT or AMO switch (any value counts as set).
    together = [name for name in (GTT_ENV, AMO_ENV) if name in environ]
    if together:
        return (
            f"mock session: {RATE_ENV} must not be set together with {' or '.join(together)}: "
            "run the order rate and GTT / AMO in separate mock runs; refusing to place orders"
        )
    return None


def order_rate(environ: Mapping[str, str], today: date) -> int:
    """The run's ``order_rate_limit_per_minute``: the switch's N (``rate_switch``), else
    ``DEFAULT_ORDER_RATE`` (600). Read only after ``rate_refusal`` passed."""
    rate = rate_switch(environ, today)
    return rate if rate is not None else DEFAULT_ORDER_RATE


def snapshot(environ: Mapping[str, str]) -> dict[str, str]:
    """The variables ``refusal``, ``rate_refusal`` and ``family_switch_refusal`` read (for the
    re-check before each state-changing call)."""
    names = (
        SESSION_ENV,
        CONFIRM_ENV,
        "TRADESMART_ENV",
        safety.FUNDED_ENV,
        RATE_ENV,
        GTT_ENV,
        AMO_ENV,
    )
    return {name: environ[name] for name in names if name in environ}
