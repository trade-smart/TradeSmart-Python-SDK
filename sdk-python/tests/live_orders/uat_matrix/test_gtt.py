"""UAT matrix family M13: GTT orders (``cases_gtt``; UAT only; writes at any hour on UAT,
owner 2026-11-13; ``cases_gtt.write_refusal`` keeps the market-hours rule for any other session).

- ``gtt-nse-b-cnc-lmt-day-buy`` (smoke): the GTT design spec §5 test under the matrix ledger: a
  far ``LTP_A_O`` GTT on NSE ``RELIANCE-EQ`` placed once, read back by tag, its trigger modified
  once,
  cancelled, confirmed gone and never fired.
- ``gtt-nse-b-cnc-lmt-day-buy-fires`` (full): an ``LTP_B_O`` GTT with the trigger above the last
  price fires at once; its far order (``add_ord_id`` = the alert id) is cancelled once.
- ``gtt_alert_types()`` and ``triggered_gtts()``: read-only (smoke).

Every GTT write goes through ``calls`` (never resent); the session teardown cancels every
pending GTT of the run once and lists any left (CHECK THE ACCOUNT). A mock session runs this
family only with the owner's switch ``TRADESMART_LIVE_MOCK_GTT`` (exactly ``gtt in mock session
<today's IST date>``; mock-session design §9 G1-G3), and then only the far GTT and the two reads
(the collection hook skips the GTT that fires); after the module ``cases_gtt.mock_cleanup``
cancels the run's own GTTs and confirms them gone (anything unconfirmed: CHECK THE ACCOUNT, an
error here).
"""

from __future__ import annotations

import os
from collections.abc import Iterator

import pytest

from tests.live_orders import mock_session
from tests.live_orders.uat_matrix import cases_gtt, family, gate
from tests.live_orders.uat_matrix.cases import Case

pytestmark = [pytest.mark.live_orders, pytest.mark.uat_matrix, pytest.mark.m_gtt]


@pytest.fixture(scope="module", autouse=True)
def _mock_session_rules(matrix: gate.MatrixSession) -> Iterator[None]:
    """A mock session sends and reads no GTT without the owner's GTT switch (the collection
    hook skips the module already: belt); with it, the clean-up of G3 runs after the module's
    cases."""
    if matrix.mock and not matrix.mock_gtt:
        pytest.skip(mock_session.NO_AMO_GTT)
    yield
    if matrix.mock:
        cases_gtt.report(cases_gtt.mock_cleanup(family.run_for(matrix)))


@pytest.mark.parametrize("case", family.params(cases_gtt.GTT_CASES))
def test_gtt_case(case: Case, matrix: gate.MatrixSession) -> None:
    if matrix.mock and case.id not in mock_session.MOCK_GTT_CASES:
        pytest.skip(mock_session.MOCK_GTT_FAR_ONLY)  # G2 (the collection hook skips it already)
    reason = cases_gtt.write_refusal(
        os.environ, uat=matrix.uat, mock=matrix.mock, mock_gtt=matrix.mock_gtt
    )
    if reason is not None:
        pytest.skip(reason)
    cases_gtt.report(cases_gtt.run_case(family.run_for(matrix), case))


@pytest.mark.smoke
def test_gtt_alert_types_are_a_list_of_words(matrix: gate.MatrixSession) -> None:
    cases_gtt.report(cases_gtt.read_alert_types(family.run_for(matrix)))


@pytest.mark.smoke
def test_triggered_gtts_are_readable(matrix: gate.MatrixSession) -> None:
    cases_gtt.report(cases_gtt.read_triggered(family.run_for(matrix)))
