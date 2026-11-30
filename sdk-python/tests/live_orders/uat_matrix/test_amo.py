"""UAT matrix family M6: after-market orders (inventory §3.2, U12; ``cases_amo``).

Outside market hours only (each segment's own session; MCX trades until 23:55 IST in winter, so
MCX AMOs wait until 00:10): far ``amo=True`` orders per segment, placed, modified, cancelled; one
AMO probe inside hours. Every AMO is cancelled and confirmed final before the run ends: the
``results`` fixture checks it after the module's tests, and also when the batch raised (an AMO
still open is CHECK THE ACCOUNT: it would reach the exchange at the open); after Ctrl-C the
session end lists the run's AMOs (``conftest.end_session``). One batch per module run. A mock
session runs this family only with the owner's switch ``TRADESMART_LIVE_MOCK_AMO`` (exactly ``amo
in mock session <today's IST date>``; mock-session design §9 G1-G4), and then only the far LIMIT
DAY cases (the collection hook skips the rest), each judged ``record``; after the module
``cases_amo.mock_cleanup`` cancels the run's own AMOs and confirms them final (anything
unconfirmed: CHECK THE ACCOUNT, an error here).
"""

from __future__ import annotations

from collections.abc import Iterator, Mapping

import pytest

from tests.live_orders import mock_session
from tests.live_orders.uat_matrix import batch, cases_amo, family, gate
from tests.live_orders.uat_matrix.batch import CaseResult
from tests.live_orders.uat_matrix.cases import Case

pytestmark = [pytest.mark.live_orders, pytest.mark.uat_matrix, pytest.mark.m_amo]


@pytest.fixture(scope="module", autouse=True)
def _mock_session_rules(matrix: gate.MatrixSession) -> Iterator[None]:
    """A mock session sends no AMO without the owner's AMO switch (the collection hook skips
    the module already: belt); with it, the clean-up of G3 runs after the module's cases (after
    the ``results`` fixture's own left-open check)."""
    if matrix.mock and not matrix.mock_amo:
        pytest.skip(mock_session.NO_AMO_GTT)
    yield
    if matrix.mock:
        batch.report(cases_amo.mock_cleanup(family.run_for(matrix)))


@pytest.fixture(scope="module")
def results(
    request: pytest.FixtureRequest, matrix: gate.MatrixSession
) -> Iterator[Mapping[str, CaseResult]]:
    with cases_amo.left_open_guard(matrix):
        yield cases_amo.module_results(request, matrix)


@pytest.mark.parametrize("case", family.params(cases_amo.AMO_CASES))
def test_amo(case: Case, results: Mapping[str, CaseResult]) -> None:
    family.report(results, case)
