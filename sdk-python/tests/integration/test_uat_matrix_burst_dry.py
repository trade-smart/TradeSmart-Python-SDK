"""Dry run of the UAT matrix family M8 (burst and pacing, and the ``stress`` tier) offline.

The real family code (``cases_burst``) places far LIMIT BUYs on NSE-B back to back through
``calls.place`` (one family-level reservation), each place on the run's place pacer (9/s) and
the session's order pacer (6/s and 540 order calls a minute, cancels counted) and the SDK's own
order limiter (10/s, 600/min), in waves that respect ``MAX_OPEN``, each wave cancelled and
confirmed before the next. The real-time cases run the harness pacers and the SDK limiter on
real time, as live (the rig keeps them on one clock): every place and cancel at 6 a second,
under the SDK's 10, never refused. The others, the stress run (650 orders at the burst's
180/min: a place and a cancel per order at 6/s) included, run the pacers and the SDK limiter on
the rig's simulated clock (D8: no real waiting); the stress run measures the ledger's fsync cost.
"""

from __future__ import annotations

import os
import threading
import time
from collections import Counter
from pathlib import Path
from typing import Any

import pytest

from tests.integration.test_mock_session_dry import SAT_11, SATURDAY, SWITCH
from tests.integration.uat_family_rig import family_rig
from tests.live_orders import mock_session, safety
from tests.live_orders.uat_matrix import batch, cases_burst
from tests.live_orders.uat_matrix import calls as calls_module
from tradesmart.errors import RateLimitError
from tradesmart.testing import drills

BURST, STRESS = cases_burst.BURST_CASES
RATE_600 = {mock_session.RATE_ENV: "600 orders per minute in mock session 2026-11-14"}


def test_the_burst_places_fifty_orders_paced_and_cancels_each_once(tmp_path: Path) -> None:
    with family_rig(tmp_path, simulated_order_clock=False) as rig:
        result = cases_burst.run_burst(rig.run, [BURST])[BURST.id]
        assert result.verdict == batch.PASS, result.reason
        placed = rig.requests("PlaceOrder")
        assert len(placed) == 50 and len({p["remarks"] for p in placed}) == 50
        assert all(p["tsym"] == "ITC-EQ" and p["trantype"] == "B" for p in placed)
        assert Counter(rig.market.cancels) == Counter(result.order_ids)
        assert len(result.order_ids) == 50
        assert all(o.status == "CANCELED" for o in rig.broker.orders)
        assert rig.market.max_open_seen <= 50
        assert rig.session.guard.declared[BURST.id] == 50  # one family-level reservation
        assert rig.session.guard.used[BURST.id] == 50
        notes = result.record["notes"]
        assert notes["placed"] == 50 and notes["waves"] == 1
        # Return times may bunch by latency jitter; the start-to-return rule is the check.
        assert cases_burst.pacing_problems(notes["stamps"]) == []
        assert len(notes["cancel_stamps"]) == 50  # every cancel timed: counted in the minute
        assert cases_burst.burst_pacing_problems(notes["stamps"], notes["cancel_stamps"]) == []
        # Real time, as live: the order pacer holds every place and cancel at 6 a second, so
        # 50 places take at least 49/6 s and the SDK's 10 a second is never reached (none of
        # its cancels refused: the verdict is PASS).
        assert notes["seconds"] >= 8.0
        assert notes["limiter_engaged"]["per_second"] is False
        assert "6/s" in notes["matrix_pacer"]  # live, the matrix order pacer caps the burst
        assert len(rig.requests("GetQuotes")) == 1  # one fresh quote per wave


def test_a_wave_quote_older_than_thirty_seconds_is_taken_again(tmp_path: Path) -> None:
    ticks = iter(range(0, 100_000, 31))  # every clock reading is 31 s after the last one

    def slow_clock() -> float:
        return float(next(ticks))

    with family_rig(tmp_path) as rig:  # the quote's age only: the rig's simulated clock
        result = cases_burst.run_burst(rig.run, [BURST], clock=slow_clock)[BURST.id]
        assert result.verdict == batch.PASS, result.reason
        assert len(rig.requests("GetQuotes")) == 50  # a fresh quote before every place


def test_the_burst_respects_max_open_in_waves(tmp_path: Path) -> None:
    with family_rig(tmp_path, max_open=20) as rig:  # the waves only: the simulated clock
        result = cases_burst.run_burst(rig.run, [BURST], clock=rig.session.clock)[BURST.id]
        assert result.verdict == batch.PASS, result.reason
        assert result.record["notes"]["waves"] == 3  # 20 + 20 + 10
        assert rig.market.max_open_seen <= 20
        assert len(rig.requests("PlaceOrder")) == 50


def test_an_rms_refusal_stops_the_burst_as_an_environment_limit(tmp_path: Path) -> None:
    with family_rig(tmp_path, rms={"ITC-EQ"}, simulated_order_clock=False) as rig:
        result = cases_burst.run_burst(rig.run, [BURST])[BURST.id]
        assert result.verdict == batch.ENV_LIMIT
        assert len(rig.requests("PlaceOrder")) == 1  # no blind repetition


def test_a_rate_rejection_fails_the_burst_and_stops_it(tmp_path: Path) -> None:
    with family_rig(tmp_path, simulated_order_clock=False) as rig:
        count: list[int] = []

        def tenth_rate_limited(kwargs: dict[str, Any]) -> None:
            count.append(1)
            if len(count) == 10:
                rig.broker.fail_next("PlaceOrder", drills.rate_limit())

        rig.market.on_place = tenth_rate_limited
        result = cases_burst.run_burst(rig.run, [BURST])[BURST.id]
        assert result.verdict == batch.FAIL and "rate" in result.reason
        assert len(rig.requests("PlaceOrder")) == 10
        assert all(o.status in ("CANCELED", "REJECTED") for o in rig.broker.orders)


def test_the_stop_file_mid_burst_stops_placing_and_cancels_what_was_placed(
    tmp_path: Path,
) -> None:
    with family_rig(tmp_path, simulated_order_clock=False) as rig:
        count: list[int] = []

        def stop_after_ten(kwargs: dict[str, Any]) -> None:
            count.append(1)
            if len(count) == 10:
                (rig.root / "STOP").write_text("stop")

        rig.market.on_place = stop_after_ten
        result = cases_burst.run_burst(rig.run, [BURST])[BURST.id]
        assert result.verdict == batch.SKIP and "STOP" in result.reason
        assert "10 of 50" in result.reason
        assert len(rig.requests("PlaceOrder")) == 10
        assert all(o.status == "CANCELED" for o in rig.broker.orders)


def test_a_place_with_an_unknown_outcome_is_check_the_account(tmp_path: Path) -> None:
    with family_rig(tmp_path, simulated_order_clock=False) as rig:
        count: list[int] = []

        def fifth_times_out(kwargs: dict[str, Any]) -> None:
            count.append(1)
            if len(count) == 5:
                rig.broker.fail_next("PlaceOrder", drills.connect_error())

        rig.market.on_place = fifth_times_out
        result = cases_burst.run_burst(rig.run, [BURST])[BURST.id]
        assert result.verdict == batch.CHECK
        assert len(rig.requests("PlaceOrder")) <= 5
        assert rig.session.guard.tripped("nse") is not None


LPP = "17070: The Price is out of the current LPP range."
RATE = "Invalid Input :  Order Recieved 202 in a current minute exceeds Limit 200 for user"


def test_an_lpp_refusal_in_a_burst_is_an_environment_limit(tmp_path: Path) -> None:
    count: list[int] = []

    def tenth_out_of_band(kwargs: dict[str, Any]) -> str | None:
        count.append(1)
        return LPP if len(count) == 10 else None

    with family_rig(tmp_path) as rig:
        rig.market.band_refusal = tenth_out_of_band
        result = cases_burst.run_burst(rig.run, [BURST], clock=rig.session.clock)[BURST.id]
        assert result.verdict == batch.ENV_LIMIT, result.reason
        assert "environment limit (LPP band)" in result.reason and LPP in result.reason
        assert rig.session.guard.tripped("nse") is None  # neutral to the breaker
        assert all(o.status in ("CANCELED", "REJECTED") for o in rig.broker.orders)


def test_an_lpp_rejection_in_the_book_stops_the_burst_after_its_wave(tmp_path: Path) -> None:
    count: list[int] = []

    def fifth_out_of_band(kwargs: dict[str, Any]) -> str | None:
        count.append(1)
        return LPP if len(count) == 5 else None

    with family_rig(tmp_path, max_open=20) as rig:
        rig.market.band_refusal = fifth_out_of_band
        result = cases_burst.run_burst(rig.run, [BURST], clock=rig.session.clock)[BURST.id]
        assert result.verdict == batch.ENV_LIMIT, result.reason
        assert len(rig.requests("PlaceOrder")) == 20  # no next wave into the same band
        assert result.record["notes"]["waves"] == 1


def test_an_order_rate_refusal_stops_the_burst_as_an_environment_limit(tmp_path: Path) -> None:
    with family_rig(tmp_path) as rig:
        count: list[int] = []

        def tenth_over_the_minute(kwargs: dict[str, Any]) -> None:
            count.append(1)
            if len(count) == 10:
                rig.broker.fail_next("PlaceOrder", drills.reject(RATE))

        rig.market.on_place = tenth_over_the_minute
        result = cases_burst.run_burst(rig.run, [BURST], clock=rig.session.clock)[BURST.id]
        assert result.verdict == batch.ENV_LIMIT, result.reason
        assert "environment limit (order rate)" in result.reason and RATE in result.reason
        assert len(rig.requests("PlaceOrder")) == 10  # no blind repetition
        assert rig.session.guard.tripped("nse") is None
        assert all(o.status in ("CANCELED", "REJECTED") for o in rig.broker.orders)


def _reservations(rig: Any) -> list[float]:
    """The session order pacer's counted calls, one time per order call (the exact pacing; the
    client stamps of the cancels' worker threads on the shared fake clock are only near it)."""
    pacer = rig.session.order_pacer
    real = pacer.reserve
    times: list[float] = []

    def spy(n: int = 1) -> float:
        now = pacer.clock()
        delay = real(n)
        if delay == 0.0:
            times.extend([now] * n)
        return float(delay)

    pacer.reserve = spy
    return times


def test_burst_order_calls_keep_the_runs_per_minute_pace_cancels_counted(tmp_path: Path) -> None:
    """The session's minute counts every order call: with room for 20 a minute, the burst's
    places and cancels together never exceed 20 in any minute."""
    with family_rig(tmp_path, pace_per_minute=20) as rig:
        assert rig.session.order_pacer.per_minute == 20
        counted = _reservations(rig)
        result = cases_burst.run_burst(rig.run, [BURST], clock=rig.session.clock)[BURST.id]
        assert result.verdict in (batch.PASS, batch.RECORD), result.reason
        notes = result.record["notes"]
        places, cancels = notes["stamps"], notes["cancel_stamps"]
        assert len(places) == len(cancels) == 50 and len(counted) == 100
        assert cases_burst.max_in_window(counted, 60.0) == 20  # places and cancels together
        assert notes["seconds"] >= 120.0  # 50 places at 20 order calls per minute


def test_the_stress_tier_runs_at_the_runs_cap_and_measures_fsync(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, record_property: Any
) -> None:
    calls: list[float] = []
    fsync = os.fsync

    def timed(fd: int) -> None:
        start = time.perf_counter()
        fsync(fd)
        calls.append(time.perf_counter() - start)

    monkeypatch.setattr(os, "fsync", timed)  # the ledger fsyncs through os.fsync
    # D8: the SDK's 600 per minute, the run's pacers, all on the rig's simulated clock.
    with family_rig(tmp_path) as rig:
        assert rig.session.order_rate == 600 and rig.session.order_pacer.per_second == 6
        counted = _reservations(rig)
        result = cases_burst.run_burst(rig.run, [STRESS], clock=rig.session.clock)[STRESS.id]
        notes = result.record["notes"]
        assert notes["placed"] == 650 and notes["waves"] == 13
        stamps, cancels = notes["stamps"], notes["cancel_stamps"]
        assert len(cancels) == 650 and len(counted) == 1300
        per_minute = cases_burst.max_in_window([s[0] for s in stamps], 60.0)
        assert notes["max_starts_per_minute"] == per_minute
        assert notes["limiter_engaged"] == cases_burst.limiter_engaged(stamps)
        # At the cap: a place and a cancel per order through the 6/s order pacer hold the
        # places near 180 a minute, every order call at 360 at most (6/s binds before the
        # minute's 540), the SDK's 600 never exceeded.
        assert cases_burst.max_in_window(counted, 60.0) <= 6 * 60
        assert cases_burst.max_in_window(counted, 1.0) <= 6
        assert per_minute >= cases_burst.BURST_PACE == 180
        assert notes["limiter_engaged"]["per_minute"] is True
        assert result.verdict == batch.PASS, result.reason
        assert f"at the run's {cases_burst.BURST_PACE}/min pace" in result.reason
        assert cases_burst.burst_pacing_problems(stamps, cancels) == []
        assert stamps[-1][1] - stamps[0][0] >= 3 * 60.0  # 1300 order calls at 6 a second
        assert rig.market.max_open_seen <= 50
        assert len(rig.market.cancels) == len(set(rig.market.cancels)) == 650
        record_property("stress_verdict", result.verdict)
        record_property("stress_max_starts_per_minute", per_minute)
        print(f"stress: {result.verdict}, max {per_minute} starts per minute")  # noqa: T201
    # Intent + outcome per place and per cancel, plus the case's record and verdict lines: the
    # fsync count is the code's, so it is bounded both ways.
    assert 4 * 650 <= len(calls) <= 4 * 650 + 20
    per_call_ms = 1000 * sum(calls) / len(calls)
    record_property("ledger_fsync_calls", len(calls))
    record_property("ledger_fsync_ms_per_call", round(per_call_ms, 3))
    # The time per fsync is the host disk's, record-only: every pacer here runs on the rig's
    # simulated clock, so it cannot change a verdict (a live stress run judges a slow disk
    # itself: "pace not reached"); a CI runner measured 50.03 ms once (Windows, 2026-12-08).
    print(f"ledger fsync: {len(calls)} calls, {per_call_ms:.3f} ms per call")  # noqa: T201


def test_a_client_side_rate_refusal_of_a_burst_cancel_fails_the_burst(tmp_path: Path) -> None:
    """The pacers keep the SDK's windows unreached: a cancel refused by the SDK's own limiter
    means the pacing failed (FAIL), and its order keeps its one cancel for the teardown."""
    with family_rig(tmp_path) as rig:
        client = rig.session.client
        cancel = client.cancel_order
        refused: list[str] = []
        lock = threading.Lock()

        def first_refused(order_id: str) -> str:
            with lock:  # the wave cancels from several threads: exactly one is refused
                refuse = not refused
                if refuse:
                    refused.append(order_id)
            if refuse:
                raise RateLimitError(
                    "client-side rate limit for orders (600 per minute)",
                    endpoint="CancelOrder",
                    http_status=None,
                )
            return cancel(order_id)

        client.cancel_order = first_refused  # type: ignore[method-assign]
        result = cases_burst.run_burst(rig.run, [BURST], clock=rig.session.clock)[BURST.id]
        assert result.verdict == batch.FAIL, result.reason
        assert "rate limit" in result.reason and "pacing" in result.reason
        [order_id] = refused
        assert not rig.session.ledger.cancel_sent(order_id)
        report = calls_module.cancel_ours(rig.session)  # the teardown: its one cancel
        assert order_id in report.cancelled
        assert Counter(rig.market.cancels)[order_id] == 1


# -- the mock-only order-rate switch (mock-session design §9 R1) ---------------------------------


def test_a_600_run_that_meets_limit_200_records_it_and_continues(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An account the vendor has not moved to 600 may still hold 200 (14 Nov 2026: "Limit 200
    for user"): the refusal is an environment limit, neutral to the breaker, and the run goes
    on."""
    with family_rig(tmp_path, rate_switch=600, now=SAT_11) as rig:
        _mock_600(rig, monkeypatch)
        assert rig.session.order_rate == 600
        assert rig.session.client.config.order_rate_limit_per_minute == 600
        assert rig.session.order_pacer.per_minute == 540
        count: list[int] = []

        def tenth_over_the_minute(kwargs: dict[str, Any]) -> None:
            count.append(1)
            if len(count) == 10:
                rig.broker.fail_next("PlaceOrder", drills.reject(RATE))

        rig.market.on_place = tenth_over_the_minute
        result = cases_burst.run_burst(rig.run, [BURST], clock=rig.session.clock)[BURST.id]
        assert result.verdict == batch.ENV_LIMIT, result.reason
        assert "environment limit (order rate)" in result.reason and RATE in result.reason
        assert rig.session.guard.tripped("nse") is None  # neutral to the breaker
        assert not rig.session.guard.stopped()
        rig.market.on_place = None
        later = cases_burst._case(20, cases_burst.FULL)  # the run goes on
        after = cases_burst.run_burst(rig.run, [later], clock=rig.session.clock)[later.id]
        assert after.verdict == batch.PASS, after.reason
        assert "the SDK allows 600" in after.reason


def test_the_stress_cap_follows_the_sessions_order_rate(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    with family_rig(tmp_path, rate_switch=600, now=SAT_11) as rig:
        _mock_600(rig, monkeypatch)
        assert cases_burst.run_limits(rig.run) == ((10, 1.0), (600, 60.0))
        assert cases_burst.run_pace(rig.run) == 540
        # each order is a place and a cancel through the 9/s order pacer: 9 * 60 / 2 a minute
        assert cases_burst.burst_pace(rig.run) == 270
        note = cases_burst.matrix_pacer_note(cases_burst.run_pace(rig.run), 600, 9)
        assert "540/min" in note and "600/min" in note and "9/s" in note
    with family_rig(tmp_path / "switched-300", rate_switch=300, now=SAT_11) as rig:
        assert cases_burst.run_limits(rig.run) == ((10, 1.0), (300, 60.0))
        assert cases_burst.run_pace(rig.run) == 270
        assert cases_burst.burst_pace(rig.run) == 135  # 270 order calls a minute, two an order
    with family_rig(tmp_path / "default") as rig:
        assert cases_burst.run_limits(rig.run) == cases_burst.LIMITS == ((10, 1.0), (600, 60.0))
        assert cases_burst.run_pace(rig.run) == cases_burst.RUN_PACE == 540
        assert cases_burst.burst_pace(rig.run) == cases_burst.BURST_PACE == 180  # 6/s, unchanged
        assert cases_burst.matrix_pacer_note(540, 600) == cases_burst.MATRIX_PACER_NOTE
        assert "6/s" in cases_burst.MATRIX_PACER_NOTE and "cancel" in cases_burst.MATRIX_PACER_NOTE


ALGO_SECOND = "ALGO_CHK: More than 10 orders received in the previous second"


def test_an_algo_chk_refusal_in_a_600_burst_is_an_environment_limit_with_the_pace(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    with family_rig(tmp_path, rate_switch=600, now=SAT_11) as rig:
        _mock_600(rig, monkeypatch)
        count: list[int] = []

        def tenth_over_the_second(kwargs: dict[str, Any]) -> None:
            count.append(1)
            if len(count) == 10:
                rig.broker.fail_next("PlaceOrder", drills.reject(ALGO_SECOND))

        rig.market.on_place = tenth_over_the_second
        result = cases_burst.run_burst(rig.run, [BURST], clock=rig.session.clock)[BURST.id]
        assert result.verdict == batch.ENV_LIMIT, result.reason
        assert "environment limit (orders per second, paced at 9/s)" in result.reason
        assert ALGO_SECOND in result.reason
        assert len(rig.requests("PlaceOrder")) == 10  # no blind repetition
        assert rig.session.guard.tripped("nse") is None  # neutral to the breaker


def test_an_algo_chk_refusal_in_an_unswitched_burst_is_still_a_failure(tmp_path: Path) -> None:
    with family_rig(tmp_path) as rig:
        count: list[int] = []

        def tenth_over_the_second(kwargs: dict[str, Any]) -> None:
            count.append(1)
            if len(count) == 10:
                rig.broker.fail_next("PlaceOrder", drills.reject(ALGO_SECOND))

        rig.market.on_place = tenth_over_the_second
        result = cases_burst.run_burst(rig.run, [BURST], clock=rig.session.clock)[BURST.id]
        assert result.verdict == batch.FAIL, result.reason  # the 6/s pacer should prevent it


def test_the_stress_tier_at_600_runs_at_nine_a_second(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    with family_rig(tmp_path, rate_switch=600, now=SAT_11) as rig:
        _mock_600(rig, monkeypatch)
        assert rig.session.order_pacer.per_second == 9 and rig.run.pacer.per_second == 9
        assert rig.session.order_pacer.per_minute == 540
        counted = _reservations(rig)
        result = cases_burst.run_burst(rig.run, [STRESS], clock=rig.session.clock)[STRESS.id]
        notes = result.record["notes"]
        assert notes["placed"] == 650 and len(counted) == 1300
        starts = [s[0] for s in notes["stamps"]]
        assert cases_burst.max_in_window(starts, 1.0) <= 9  # never above the order pacer
        assert cases_burst.max_in_window(counted, 1.0) <= 9
        assert cases_burst.max_in_window(counted, 60.0) <= 540  # cancels counted in the minute
        problems = cases_burst.burst_pacing_problems(
            notes["stamps"], notes["cancel_stamps"], cases_burst.run_limits(rig.run)
        )
        assert problems == []
        assert notes["max_starts_per_minute"] >= 270  # the real pace: place + cancel at 9/s
        assert notes["limiter_engaged"]["per_minute"] is True
        assert result.verdict == batch.PASS, result.reason
        assert "at the run's 270/min pace" in result.reason
        assert "9/s" in notes["matrix_pacer"] and "600/min" in notes["matrix_pacer"]


def _mock_600(rig: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    """The rig's session in mock mode on Saturday (the offline broker host plays production)
    with the owner's rate switch at 600 (``test_mock_session_dry.make_mock`` plus the switch)."""
    session = rig.session
    monkeypatch.setattr(
        mock_session, "PRODUCTION_HOST", safety._rest_host(session.client.config.base_url)
    )
    session.mock_date = SATURDAY
    session.mock_environ = {**SWITCH, **RATE_600}
    session.today = lambda: SATURDAY
    assert session.mock is True and session.mock_refusal() is None
