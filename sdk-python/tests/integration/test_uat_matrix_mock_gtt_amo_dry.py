"""Dry run of the GTT and AMO families in a mock session, each behind its own switch.

Mock-session design §9 G1-G4 (owner, 2026-11-28): the GTT family (``m_gtt``) runs in a mock
session only with ``TRADESMART_LIVE_MOCK_GTT`` exactly ``gtt in mock session <today's IST
date>`` and then only its far case (``mock_session.MOCK_GTT_CASES``: no GTT is made to fire on the
production host); the AMO family (``m_amo``) only with ``TRADESMART_LIVE_MOCK_AMO`` exactly ``amo
in mock session <today's IST date>`` and then only its far LIMIT DAY cases
(``mock_session.MOCK_AMO_CASES``), each judged ``record`` with the status and the AMO window seen.
After each family (and in the session teardown) everything of the run is cancelled and confirmed
gone / final; anything unconfirmed is CHECK THE ACCOUNT. The real family code runs on the
offline broker (``GttMarket``, ``AmoMarket``), every mock check real: the offline broker's host
stands in for the production host.
"""

from __future__ import annotations

import json
from datetime import date, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest

from tests.integration.test_uat_matrix_amo_dry import AmoMarket
from tests.integration.test_uat_matrix_gtt_dry import GttMarket, refuse_first_cancel
from tests.integration.uat_family_rig import family_rig
from tests.integration.uat_t7_rig import add_mcx
from tests.live_orders import mock_session, safety
from tests.live_orders.safety import CHECK_THE_ACCOUNT, Refusal
from tests.live_orders.uat_matrix import batch, calls, cases, cases_amo, cases_gtt, family, pricing
from tests.live_orders.uat_matrix.calls import CaseRef
from tests.live_orders.uat_matrix.guard import StopRun
from tradesmart.models.base import IST

SATURDAY = date(2026, 11, 14)
SUNDAY = date(2026, 11, 15)
SAT_10 = datetime(2026, 11, 14, 10, 0, tzinfo=IST)  # a mock session runs on a weekend
GTT_PHRASE = "gtt in mock session 2026-11-14"
AMO_PHRASE = "amo in mock session 2026-11-14"
FAR = cases_gtt.FAR
FIRES = cases_gtt.FIRES
AMO_BY_ID = {c.id: c for c in cases_amo.AMO_CASES}
NSE_AMO = AMO_BY_ID["amo-nse-b-mis-lmt-day-buy"]


def _mock_on(rig: Any, monkeypatch: pytest.MonkeyPatch, *, gtt: bool, amo: bool) -> None:
    """The rig's session in mock mode for Saturday 2026-11-14, every mock check real, with the
    owner's GTT and / or AMO switch (kept in the snapshot, as the gate does)."""
    session = rig.session
    host = safety._rest_host(session.client.config.base_url)
    assert host
    monkeypatch.setattr(mock_session, "PRODUCTION_HOST", host)
    environ = {
        mock_session.SESSION_ENV: "2026-11-14",
        mock_session.CONFIRM_ENV: "mock session 2026-11-14",
    }
    if gtt:
        environ[mock_session.GTT_ENV] = GTT_PHRASE
    if amo:
        environ[mock_session.AMO_ENV] = AMO_PHRASE
    session.uat = False
    session.mock = True
    session.mock_date = SATURDAY
    session.today = lambda: SATURDAY
    session.mock_environ = mock_session.snapshot(environ)
    session.mock_gtt = gtt
    session.mock_amo = amo
    assert session.mock_refusal() is None


def _pending_ids(rig: Any) -> set[str]:
    return {str(g.alert_id) for g in rig.session.client.pending_gtts()}


def _status(rig: Any, order_id: str) -> str:
    return str(next(o.status for o in rig.broker.orders if o.id == order_id))


def _gtt_plan(rig: Any) -> dict[str, Any]:
    contract = rig.run.contracts.contracts[cases_gtt.ROLE]
    snapshot = pricing.fresh_quote(rig.session.client, contract)
    from tests.live_orders import gtt

    trigger = gtt.gtt_trigger(snapshot.last_price, snapshot.tick_size, gtt.PLACE_FACTOR)
    return cases_gtt._plan(contract, "LTP_A_O", trigger, pricing.far_buy(snapshot))  # type: ignore[arg-type]


def _place_gtt(rig: Any) -> str:
    """One far GTT of the run through the never-resend wrapper (left pending)."""
    ref = CaseRef(FAR.id, "nse")
    rig.session.guard.reserve(ref.case_id, 1)
    placed = calls.gtt_place(rig.session, _gtt_plan(rig), ref)
    assert placed.alert_id
    return placed.alert_id


def _place_foreign_gtt(rig: Any) -> str:
    alert_id = rig.session.client.place_gtt(  # someone else's GTT (not through calls), far
        exchange="NSE", tradingsymbol="ITC-EQ", alert_type="LTP_A_O",
        trigger_value=Decimal("1300.00"), quantity=1, transaction_type="BUY", product="CNC",
        order_type="LIMIT", price=Decimal("350.00"), tag="by-hand",
    )  # fmt: skip
    return str(alert_id)


def _place_amo(rig: Any, case: Any = NSE_AMO) -> str:
    """One far AMO of the run through the never-resend wrapper (left open)."""
    contract = rig.run.contracts.contracts[case.role]
    snapshot = pricing.fresh_quote(rig.session.client, contract)
    rig.session.guard.reserve(case.id, 1)
    outcome = calls.place(
        rig.session, cases_amo.amo_plan(case, contract, snapshot), CaseRef(case.id, case.segment)
    )
    assert outcome.order_id
    return str(outcome.order_id)


def _place_foreign_order(rig: Any) -> str:
    order_id = rig.session.client.place_order(
        exchange="NSE", tradingsymbol="ITC-EQ", transaction_type="BUY", quantity=1,
        product="CNC", order_type="LMT", price=Decimal("390.00"), validity="DAY",
        tag="someone-else",
    )  # fmt: skip
    return str(order_id)


# -- GTT: behind its own switch, far case only ----------------------------------------------------


def test_with_the_gtt_switch_the_far_gtt_runs_with_day_validity(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    with family_rig(tmp_path, market_type=GttMarket, now=SAT_10) as rig:
        _mock_on(rig, monkeypatch, gtt=True, amo=False)
        result = cases_gtt.run_case(rig.run, FAR)
        assert result.verdict == batch.PASS, result.reason
        [place] = rig.requests("PlaceGTTOrder")
        assert place["validity"] == "DAY" and place["ai_t"] == "LTP_A_O"
        assert len(rig.requests("ModifyGTTOrder")) == len(rig.requests("CancelGTTOrder")) == 1
        assert rig.requests("PlaceOrder") == [] and rig.session.client.pending_gtts() == []
        assert rig.records()[0]["case_id"] == FAR.id


def test_with_the_gtt_switch_the_fires_gtt_skips_naming_the_rule_and_sends_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    with family_rig(tmp_path, market_type=GttMarket, now=SAT_10) as rig:
        _mock_on(rig, monkeypatch, gtt=True, amo=False)
        before = len(rig.broker.requests)
        result = cases_gtt.run_case(rig.run, FIRES)
        assert result.verdict == batch.SKIP and result.reason == mock_session.MOCK_GTT_FAR_ONLY
        assert len(rig.broker.requests) == before  # not even a quote


def test_without_the_gtt_switch_every_gtt_case_skips_and_sends_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    with family_rig(tmp_path, market_type=GttMarket, now=SAT_10) as rig:
        _mock_on(rig, monkeypatch, gtt=False, amo=True)  # the AMO switch never opens GTT
        for case in cases_gtt.GTT_CASES:
            result = cases_gtt.run_case(rig.run, case)
            assert result.verdict == batch.SKIP and result.reason == mock_session.NO_AMO_GTT
        assert rig.requests("PlaceGTTOrder") == []
        with pytest.raises(Refusal, match="mock session"):
            calls.gtt_place(rig.session, _gtt_plan(rig), CaseRef(FAR.id, "nse"))
        assert rig.requests("PlaceGTTOrder") == []


def test_the_gtt_write_rule_follows_the_switch_with_no_hours_check() -> None:
    sat_16 = datetime(2026, 11, 14, 16, 0, tzinfo=IST)
    assert cases_gtt.write_refusal({}, sat_16, mock=True) == mock_session.NO_AMO_GTT
    assert cases_gtt.write_refusal({}, sat_16, mock=True, mock_gtt=True) is None


def test_a_mock_far_gtt_after_midnight_sends_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    with family_rig(tmp_path, market_type=GttMarket, now=SAT_10) as rig:
        _mock_on(rig, monkeypatch, gtt=True, amo=False)
        rig.session.today = lambda: SUNDAY  # the run crossed midnight IST
        result = cases_gtt.run_case(rig.run, FAR)
        assert result.verdict == batch.SKIP and "today" in result.reason
        assert rig.requests("PlaceGTTOrder") == []


def test_the_gtt_wrappers_refuse_a_case_that_could_fire_and_a_gtt_validity(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    with family_rig(tmp_path, market_type=GttMarket, now=SAT_10) as rig:
        _mock_on(rig, monkeypatch, gtt=True, amo=False)
        plan = _gtt_plan(rig)
        rig.session.guard.reserve(FIRES.id, 1)
        with pytest.raises(Refusal, match="G2"):
            calls.gtt_place(rig.session, plan, CaseRef(FIRES.id, "nse"))
        rig.session.guard.reserve(FAR.id, 1)
        with pytest.raises(Refusal, match="DAY"):
            calls.gtt_place(rig.session, {**plan, "alert_validity": "GTT"}, CaseRef(FAR.id, "nse"))
        assert rig.requests("PlaceGTTOrder") == []


def test_the_gtt_modify_refuses_a_missing_and_a_gtt_alert_validity(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    with family_rig(tmp_path, market_type=GttMarket, now=SAT_10) as rig:
        _mock_on(rig, monkeypatch, gtt=True, amo=False)
        alert_id = _place_gtt(rig)
        ref = CaseRef(FAR.id, "nse")
        with pytest.raises(Refusal, match="DAY"):  # no alert_validity in the fields
            calls.gtt_modify(rig.session, alert_id, ref, trigger_value=Decimal("1250.00"))
        with pytest.raises(Refusal, match="DAY"):
            calls.gtt_modify(rig.session, alert_id, ref,
                             trigger_value=Decimal("1250.00"), alert_validity="GTT")  # fmt: skip
        assert rig.requests("ModifyGTTOrder") == []


def test_the_gtt_switch_rechecks_before_the_place_and_the_modify(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    with family_rig(tmp_path, market_type=GttMarket, now=SAT_10) as rig:
        _mock_on(rig, monkeypatch, gtt=True, amo=False)
        alert_id = _place_gtt(rig)
        stale = {**rig.session.mock_environ, mock_session.GTT_ENV: "gtt in mock session 2026-11-13"}
        rig.session.mock_environ = stale
        with pytest.raises(StopRun, match=mock_session.GTT_ENV):
            calls.gtt_modify(rig.session, alert_id, CaseRef(FAR.id, "nse"),
                             trigger_value=Decimal("1250.00"), alert_validity="DAY")  # fmt: skip
        assert rig.requests("ModifyGTTOrder") == []
        cancel = calls.gtt_cancel(rig.session, alert_id, CaseRef(FAR.id, "nse"))  # still goes out
        assert cancel.verdict == calls.ACKNOWLEDGED and _pending_ids(rig) == set()


def test_the_gtt_mock_cleanup_cancels_only_the_runs_gtt_and_confirms_it_gone(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    with family_rig(tmp_path, market_type=GttMarket, now=SAT_10) as rig:
        _mock_on(rig, monkeypatch, gtt=True, amo=False)
        ours = _place_gtt(rig)
        foreign = _place_foreign_gtt(rig)
        result = cases_gtt.mock_cleanup(rig.run)
        assert result.verdict == batch.PASS, result.reason
        assert [c["al_id"] for c in rig.requests("CancelGTTOrder")] == [ours]
        assert _pending_ids(rig) == {foreign}  # the unrelated GTT is untouched
        record = rig.records()[-1]
        assert record["case_id"] == cases_gtt.MOCK_CLEANUP.id
        assert record["notes"]["gtts_cancelled"] == [ours]


def test_gtt_left_behind_is_check_the_account(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    with family_rig(tmp_path, market_type=GttMarket, now=SAT_10) as rig:
        _mock_on(rig, monkeypatch, gtt=True, amo=False)
        ours = _place_gtt(rig)
        rig.session.client.cancel_gtt = lambda alert_id: alert_id  # type: ignore[method-assign]
        result = cases_gtt.mock_cleanup(rig.run)
        assert result.verdict == batch.CHECK and CHECK_THE_ACCOUNT in result.reason
        assert ours in result.reason and ours in _pending_ids(rig)
        assert rig.session.guard.tripped("nse") is not None


def test_a_gtt_cancel_with_an_unknown_outcome_is_check_the_account(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    with family_rig(tmp_path, market_type=GttMarket, now=SAT_10) as rig:
        _mock_on(rig, monkeypatch, gtt=True, amo=False)
        ours = _place_gtt(rig)

        def lost(alert_id: str) -> str:
            raise TimeoutError("read timed out")  # sent, the answer lost; still pending

        rig.session.client.cancel_gtt = lost  # type: ignore[method-assign]
        result = cases_gtt.mock_cleanup(rig.run)
        assert result.verdict == batch.CHECK and CHECK_THE_ACCOUNT in result.reason
        assert ours in result.reason


def test_an_unreadable_gtt_list_at_the_mock_cleanup_is_check_the_account(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    with family_rig(tmp_path, market_type=GttMarket, now=SAT_10) as rig:
        _mock_on(rig, monkeypatch, gtt=True, amo=False)
        _place_gtt(rig)

        def unreadable(*args: Any, **kwargs: Any) -> Any:
            raise TimeoutError("read timed out")

        rig.session.client.pending_gtts = unreadable  # type: ignore[method-assign]
        result = cases_gtt.mock_cleanup(rig.run)
        assert result.verdict == batch.CHECK and CHECK_THE_ACCOUNT in result.reason
        assert rig.requests("CancelGTTOrder") == []


def test_the_gtt_mock_cleanup_without_a_gtt_of_the_run_reads_and_sends_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    with family_rig(tmp_path, market_type=GttMarket, now=SAT_10) as rig:
        _mock_on(rig, monkeypatch, gtt=True, amo=False)
        _place_foreign_gtt(rig)
        before = len(rig.broker.requests)
        result = cases_gtt.mock_cleanup(rig.run)
        assert result.verdict == batch.SKIP
        assert len(rig.broker.requests) == before


def test_the_gtt_mock_cleanup_after_ctrl_c_sends_nothing_and_is_check_the_account(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    with family_rig(tmp_path, market_type=GttMarket, now=SAT_10) as rig:
        _mock_on(rig, monkeypatch, gtt=True, amo=False)
        ours = _place_gtt(rig)
        rig.session.interrupted = True
        before = len(rig.broker.requests)
        result = cases_gtt.mock_cleanup(rig.run)
        assert result.verdict == batch.CHECK and CHECK_THE_ACCOUNT in result.reason
        assert len(rig.broker.requests) == before and ours in _pending_ids(rig)


def test_the_mock_teardown_cancels_only_the_runs_gtt(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    with family_rig(tmp_path, market_type=GttMarket, now=SAT_10) as rig:
        _mock_on(rig, monkeypatch, gtt=True, amo=False)
        ours = _place_gtt(rig)
        foreign = _place_foreign_gtt(rig)
        report = calls.teardown(rig.session)
        assert report is not None and report.gtts is not None
        assert report.gtts.cancelled == [ours] and report.gtts.left == []
        assert foreign in report.gtts.untouched and _pending_ids(rig) == {foreign}


# -- AMO: behind its own switch, far LIMIT cases only, judged record ------------------------------


def _mock_amo_run(rig: Any) -> dict[str, batch.CaseResult]:
    add_mcx(rig)
    return cases_amo.run_amo(rig.run, cases_amo.AMO_CASES, SAT_10)


def test_with_the_amo_switch_only_the_far_limit_cases_are_placed_and_recorded(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    with family_rig(tmp_path, market_type=AmoMarket, now=SAT_10) as rig:
        _mock_on(rig, monkeypatch, gtt=False, amo=True)
        results = _mock_amo_run(rig)
        for case in cases_amo.AMO_CASES:
            result = results[case.id]
            if case.id in mock_session.MOCK_AMO_CASES:
                assert result.verdict == batch.RECORD, (case.id, result.reason)
            else:
                assert result.verdict == batch.SKIP, case.id
                assert result.reason == mock_session.MOCK_AMO_FAR_ONLY, case.id
        placed = rig.requests("PlaceOrder")
        assert len(placed) == len(mock_session.MOCK_AMO_CASES)
        assert all(p["amo"] == "Yes" and p["prctyp"] == "LMT" for p in placed)  # never MARKET
        assert all(p["ret"] == "DAY" for p in placed)
        assert all(o.status in ("CANCELED", "REJECTED") for o in rig.broker.orders)
        assert cases_amo.left_open(rig.session) == []


def test_the_amo_verdict_is_record_with_the_observed_status_and_the_amo_window(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    with family_rig(tmp_path, market_type=AmoMarket, now=SAT_10) as rig:
        _mock_on(rig, monkeypatch, gtt=False, amo=True)
        result = cases_amo.run_amo(rig.run, [NSE_AMO], SAT_10)[NSE_AMO.id]
        assert result.verdict == batch.RECORD and result.verdict != batch.PASS
        seen = result.record["notes"]["mock_amo"]
        assert seen["status"] == "OPEN"  # observed while it rested, before its cancel
        assert seen["amo_window"]["open"] is True
        assert seen["amo_window"]["segment"] == "nse"
        assert seen["amo_window"]["seen_at"] == "Sat 2026-11-14 10:00 IST"
        assert result.status == "CANCELED"


def test_without_the_amo_switch_no_amo_is_sent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    with family_rig(tmp_path, market_type=AmoMarket, now=SAT_10) as rig:
        _mock_on(rig, monkeypatch, gtt=True, amo=False)  # the GTT switch never opens AMO
        results = _mock_amo_run(rig)
        assert {r.verdict for r in results.values()} == {batch.SKIP}
        assert {r.reason for r in results.values()} == {mock_session.NO_AMO_GTT}
        assert rig.requests("PlaceOrder") == []
        with pytest.raises(Refusal, match="mock session"):
            _place_amo(rig)
        assert rig.requests("PlaceOrder") == []


def test_the_amo_wrapper_refuses_a_case_outside_the_far_set_and_a_market_amo(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    with family_rig(tmp_path, market_type=AmoMarket, now=SAT_10) as rig:
        _mock_on(rig, monkeypatch, gtt=False, amo=True)
        stop = AMO_BY_ID["amo-nse-b-mis-sl-lmt-day-buy"]
        with pytest.raises(Refusal, match="G2"):
            _place_amo(rig, stop)
        contract = rig.run.contracts.contracts[NSE_AMO.role]
        snapshot = pricing.fresh_quote(rig.session.client, contract)
        plan = {**cases_amo.amo_plan(NSE_AMO, contract, snapshot), "order_type": "MKT"}
        plan.pop("price", None)
        rig.session.guard.reserve(NSE_AMO.id, 1)
        with pytest.raises(Refusal, match="LIMIT"):
            calls.place(rig.session, plan, CaseRef(NSE_AMO.id, "nse"))
        assert rig.requests("PlaceOrder") == []


def test_the_amo_switch_rechecks_before_the_place(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    with family_rig(tmp_path, market_type=AmoMarket, now=SAT_10) as rig:
        _mock_on(rig, monkeypatch, gtt=False, amo=True)
        stale = {**rig.session.mock_environ, mock_session.AMO_ENV: "amo in mock session 2026-11-13"}
        rig.session.mock_environ = stale
        with pytest.raises(StopRun, match=mock_session.AMO_ENV):
            _place_amo(rig)
        assert rig.requests("PlaceOrder") == []


def test_the_amo_mock_cleanup_cancels_only_the_runs_amo_and_confirms_it_final(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    with family_rig(tmp_path, market_type=AmoMarket, now=SAT_10) as rig:
        _mock_on(rig, monkeypatch, gtt=False, amo=True)
        ours = _place_amo(rig)
        foreign = _place_foreign_order(rig)
        result = cases_amo.mock_cleanup(rig.run)
        assert result.verdict == batch.PASS, result.reason
        assert rig.market.cancels == [ours]  # one cancel, ours only
        assert _status(rig, ours) == "CANCELED" and _status(rig, foreign) == "OPEN"
        record = rig.records()[-1]
        assert record["case_id"] == cases_amo.MOCK_CLEANUP.id
        assert record["notes"]["amos_cancelled"] == [ours]
        assert cases_amo.left_open(rig.session) == []


def test_an_amo_cancel_refused_by_the_rate_limit_fails_and_is_left_for_the_teardown(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Order rate 600 design §5.3: the SDK's own rate limit refused the cleanup's cancel (not
    sent): FAIL, nothing waited for or noted left open, and the teardown sends its one cancel."""
    with family_rig(tmp_path, market_type=AmoMarket, now=SAT_10) as rig:
        _mock_on(rig, monkeypatch, gtt=False, amo=True)
        ours = _place_amo(rig)
        refuse_first_cancel(rig.session.client)
        result = cases_amo.mock_cleanup(rig.run)
        assert result.verdict == batch.FAIL, result.reason
        assert "not sent" in result.reason and "left for the teardown" in result.reason
        assert ours in result.reason
        lines = [json.loads(x) for x in rig.session.ledger.path.read_text("utf-8").splitlines()]
        assert not any(x["type"] in ("stuck", "amo_left_open") for x in lines)
        assert rig.session.guard.tripped("nse") is None
        assert rig.market.cancels == []
        report = calls.teardown(rig.session)
        assert report is not None and report.cancelled == [ours]
        assert rig.market.cancels == [ours]  # exactly one CancelOrder reached the broker


def test_amo_left_behind_is_check_the_account(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    with family_rig(tmp_path, market_type=AmoMarket, now=SAT_10, stuck={"ITC-EQ"}) as rig:
        _mock_on(rig, monkeypatch, gtt=False, amo=True)
        result = cases_amo.run_amo(rig.run, [NSE_AMO], SAT_10)[NSE_AMO.id]
        [order_id] = result.order_ids
        assert _status(rig, order_id) not in ("CANCELED", "REJECTED")  # its cancel did nothing
        cleanup = cases_amo.mock_cleanup(rig.run)
        assert cleanup.verdict == batch.CHECK and CHECK_THE_ACCOUNT in cleanup.reason
        assert order_id in cleanup.reason
        assert rig.session.guard.tripped("nse") is not None
        assert len(rig.market.cancels) == 1  # one cancel per order, never a second


def test_an_unreadable_book_after_the_amo_cancel_says_so_not_still_open(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """orders() unreadable until the deadline: the record says it could not be read (and is
    still CHECK THE ACCOUNT), never that the AMO is still open."""
    with family_rig(tmp_path, market_type=AmoMarket, now=SAT_10, stuck={"ITC-EQ"}) as rig:
        _mock_on(rig, monkeypatch, gtt=False, amo=True)
        ours = _place_amo(rig)
        real_orders = rig.session.client.orders

        def orders_then_unreadable(*args: Any, **kwargs: Any) -> Any:
            if rig.market.cancels:  # the cancel went out: the confirm reads fail
                raise TimeoutError("read timed out")
            return real_orders(*args, **kwargs)

        rig.session.client.orders = orders_then_unreadable  # type: ignore[method-assign]
        result = cases_amo.mock_cleanup(rig.run)
        assert result.verdict == batch.CHECK and CHECK_THE_ACCOUNT in result.reason
        assert "could not be read" in result.reason and ours in result.reason
        assert "still open" not in result.reason
        assert len(rig.market.cancels) == 1


def test_an_amo_cancel_with_an_unknown_outcome_is_check_the_account(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    with family_rig(tmp_path, market_type=AmoMarket, now=SAT_10, stuck={"ITC-EQ"}) as rig:
        _mock_on(rig, monkeypatch, gtt=False, amo=True)
        ours = _place_amo(rig)

        def lost(order_id: str, **kwargs: Any) -> str:
            raise TimeoutError("read timed out")

        rig.session.client.cancel_order = lost  # type: ignore[method-assign]
        result = cases_amo.mock_cleanup(rig.run)
        assert result.verdict == batch.CHECK and CHECK_THE_ACCOUNT in result.reason
        assert ours in result.reason


def test_an_amo_place_with_an_unknown_outcome_is_check_the_account_at_the_cleanup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    with family_rig(tmp_path, market_type=AmoMarket, now=SAT_10) as rig:
        _mock_on(rig, monkeypatch, gtt=False, amo=True)
        tag = rig.session.ledger.new_tag(NSE_AMO.id)
        rig.session.ledger.intent(tag, NSE_AMO.id, "place", segment="nse")  # no outcome
        result = cases_amo.mock_cleanup(rig.run)
        assert result.verdict == batch.CHECK and tag in result.reason


def test_the_amo_mock_cleanup_without_an_amo_of_the_run_sends_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    with family_rig(tmp_path, market_type=AmoMarket, now=SAT_10) as rig:
        _mock_on(rig, monkeypatch, gtt=False, amo=True)
        _place_foreign_order(rig)
        before = len(rig.broker.requests)
        result = cases_amo.mock_cleanup(rig.run)
        assert result.verdict == batch.SKIP
        assert len(rig.broker.requests) == before


def test_the_amo_mock_cleanup_outside_a_mock_session_sends_nothing(tmp_path: Path) -> None:
    with family_rig(tmp_path, market_type=AmoMarket, now=SAT_10) as rig:
        before = len(rig.broker.requests)
        result = cases_amo.mock_cleanup(rig.run)
        assert result.verdict == batch.SKIP and "teardown" in result.reason
        assert len(rig.broker.requests) == before


def test_the_mock_teardown_cancels_only_the_runs_amo(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    with family_rig(tmp_path, market_type=AmoMarket, now=SAT_10) as rig:
        _mock_on(rig, monkeypatch, gtt=False, amo=True)
        ours = _place_amo(rig)
        foreign = _place_foreign_order(rig)
        report = calls.teardown(rig.session)
        assert report is not None and report.cancelled == [ours]
        assert _status(rig, ours) == "CANCELED" and _status(rig, foreign) == "OPEN"


def test_the_mock_amo_module_results_skip_everything_without_the_switch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    class _Request:
        node = None

    selected = [NSE_AMO, AMO_BY_ID["amo-nse-b-mis-lmt-ioc-buy"]]
    monkeypatch.setattr(family, "selected_cases", lambda request: selected)
    with family_rig(tmp_path, market_type=AmoMarket, now=SAT_10) as rig:
        _mock_on(rig, monkeypatch, gtt=False, amo=False)
        results = cases_amo.module_results(_Request(), rig.session, SAT_10)
        assert {r.reason for r in results.values()} == {mock_session.NO_AMO_GTT}
        rig.session.mock_amo = True
        rig.session.mock_environ = {**rig.session.mock_environ, mock_session.AMO_ENV: AMO_PHRASE}
        monkeypatch.setattr(family, "run_for", lambda session: rig.run)
        results = cases_amo.module_results(_Request(), rig.session, SAT_10)
        assert results[NSE_AMO.id].verdict == batch.RECORD
        assert results["amo-nse-b-mis-lmt-ioc-buy"].reason == mock_session.MOCK_AMO_FAR_ONLY
        assert NSE_AMO.outcome == cases.RECORD
