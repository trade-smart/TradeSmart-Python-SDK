"""LPP-band and order-rate refusals are environment limits, neutral to the segment breaker.

Production refused orders with ``17070: The Price is out of the current LPP range.`` (the order
book, after an acknowledged place) and with ``Order Recieved 202 in a current minute exceeds
Limit 200 for user`` (the REST reply). Both finish ``ENV_LIMIT`` and neither adds to nor resets the
segment's unexpected-rejection count; neither skips the rest of the family.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from tests.integration.uat_family_rig import family_rig
from tests.live_orders.uat_matrix import batch, cases, family
from tests.live_orders.uat_matrix.cases import Case
from tradesmart.testing import drills

LPP = "17070: The Price is out of the current LPP range."
# BSE's wording, in the REST reply of a BFO option SELL (production mock session, 28 Nov 2026)
BSE_LPP = "SELL ORDER PRICE [0.10000000] IS BEYOND LPP LIMIT: [36.00000000]"
RATE = "Invalid Input :  Order Recieved 202 in a current minute exceeds Limit 200 for user"
REAL = "Rejected : ORA:something the case did not expect"
SHAPES = [c for c in cases.CASES if c.family == "shapes"]


def _nse_cases() -> list[Case]:
    wanted = [("nse-b", "MIS", "BUY"), ("nse-b", "MIS", "SELL"), ("nse-t", "MIS", "BUY"),
              ("nse-t", "MIS", "SELL")]  # fmt: skip
    return [
        next(
            c
            for c in SHAPES
            if (c.role, c.product, c.side, c.prctyp, c.ret) == (*w, "LMT", "DAY") and not c.canary
        )
        for w in wanted
    ]


def _run_sequence(tmp_path: Path, script: list[str]) -> tuple[list[str], str | None]:
    """The nse cases one by one, the n-th placed order refused with ``script[n]``."""
    verdicts: list[str] = []
    calls: list[str] = []

    def refusal(kwargs: dict[str, Any]) -> str | None:
        calls.append("x")
        return script[len(calls) - 1]

    with family_rig(tmp_path) as rig:
        rig.market.band_refusal = refusal
        for case in _nse_cases()[: len(script)]:
            verdicts.append(family.run_cases(rig.run, [case])[case.id].verdict)
        return verdicts, rig.session.guard.tripped("nse")


def test_an_lpp_refusal_in_the_order_book_is_an_environment_limit(tmp_path: Path) -> None:
    case = _nse_cases()[0]
    with family_rig(tmp_path) as rig:
        rig.market.band_refusal = lambda kwargs: LPP
        result = family.run_cases(rig.run, [case])[case.id]
        assert result.verdict == batch.ENV_LIMIT, result.reason
        assert result.reason.startswith("environment limit (LPP band): ")
        assert LPP in result.reason
        assert "shapes" not in rig.run.issues.rms_families  # the family is not skipped


def test_an_order_rate_refusal_in_the_rest_reply_is_an_environment_limit(tmp_path: Path) -> None:
    case = _nse_cases()[0]
    with family_rig(tmp_path) as rig:
        rig.market.on_place = lambda kwargs: rig.broker.fail_next("PlaceOrder", drills.reject(RATE))
        result = family.run_cases(rig.run, [case])[case.id]
        assert result.verdict == batch.ENV_LIMIT, result.reason
        assert result.reason.startswith("environment limit (order rate): ")
        assert "shapes" not in rig.run.issues.rms_families


def test_the_bse_lpp_wording_in_the_rest_reply_is_an_environment_limit(tmp_path: Path) -> None:
    case = _nse_cases()[0]
    with family_rig(tmp_path) as rig:
        rig.market.on_place = lambda kwargs: rig.broker.fail_next(
            "PlaceOrder", drills.reject(BSE_LPP)
        )
        result = family.run_cases(rig.run, [case])[case.id]
        assert result.verdict == batch.ENV_LIMIT, result.reason
        assert result.reason.startswith("environment limit (LPP band): ")
        assert BSE_LPP in result.reason


def test_the_family_continues_after_an_lpp_refusal(tmp_path: Path) -> None:
    first, second = _nse_cases()[:2]
    with family_rig(tmp_path) as rig:
        buy = ("B", "BUY")
        rig.market.band_refusal = lambda kw: LPP if str(kw["transaction_type"]) in buy else None
        assert family.run_cases(rig.run, [first])[first.id].verdict == batch.ENV_LIMIT
        later = family.run_cases(rig.run, [second])[second.id]
        assert later.verdict != batch.SKIP, later.reason


@pytest.mark.parametrize("message", [LPP, BSE_LPP, RATE])
def test_an_environment_refusal_between_real_ones_does_not_reset_the_breaker(
    tmp_path: Path, message: str
) -> None:
    verdicts, tripped = _run_sequence(tmp_path, [REAL, REAL, message, REAL])
    assert verdicts[2] == batch.ENV_LIMIT, verdicts
    assert tripped is not None  # real, real, (neutral), real: the third real one trips


@pytest.mark.parametrize("message", [LPP, BSE_LPP, RATE])
def test_an_environment_refusal_does_not_count_for_the_breaker(
    tmp_path: Path, message: str
) -> None:
    verdicts, tripped = _run_sequence(tmp_path, [REAL, REAL, message])
    assert verdicts[2] == batch.ENV_LIMIT, verdicts
    assert tripped is None  # two real ones and a neutral one are not three


def _option_case(side: str) -> Case:
    return next(
        c
        for c in SHAPES
        if (c.role, c.side, c.prctyp, c.ret) == ("nfo-nifty-ce-atm", side, "LMT", "DAY")
        and not c.canary
    )


def _band(rig: Any, **band: str) -> None:
    """The quote of the NIFTY ATM call carries an LPP band (spec 2026-11-14 §9)."""
    inst = next(i for i in rig.market.instruments.values() if i.role == "nfo-nifty-ce-atm")
    rig.broker.set_quote(inst.exchange, inst.token, **band)


@pytest.mark.parametrize(
    ("side", "band"), [("BUY", {"llpp": "148.00"}), ("SELL", {"ulpp": "152.00"})]
)
def test_band_too_narrow_skips_not_sends(tmp_path: Path, side: str, band: dict[str, str]) -> None:
    # The call trades at 150.00: a far option BUY (144) raised to 148, or a far SELL (156) lowered
    # to 152, is within 2 % of the last price. The case is skipped, nothing is sent.
    case = _option_case(side)
    with family_rig(tmp_path) as rig:
        _band(rig, **band)
        result = family.run_cases(rig.run, [case])[case.id]
        assert result.verdict == batch.SKIP, result.reason
        assert result.reason.startswith("LPP band too narrow"), result.reason
        assert rig.requests("PlaceOrder") == []


def test_a_far_price_inside_the_lpp_band_is_sent_at_the_band(tmp_path: Path) -> None:
    case = _option_case("BUY")
    with family_rig(tmp_path) as rig:
        _band(rig, llpp="146.01", ulpp="160.00")
        result = family.run_cases(rig.run, [case])[case.id]
        assert result.verdict != batch.SKIP, result.reason
        (placed,) = rig.requests("PlaceOrder")
        assert placed["prc"] == "146.05"  # 144.00 raised into the band, rounded up to the tick
