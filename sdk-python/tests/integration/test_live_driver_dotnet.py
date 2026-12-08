""".NET in the matrix: the offline end-to-end check of the .NET driver seam.

Everything is offline. Every environment is a mapping given to the code under test: no real
``TRADESMART_LIVE_*`` variable is read or set, no account exists, no order is placed. The matrix
session's gate is given the matrix's fake mapping; the driver process is given that mapping
without the two order opt-ins (the offline program never reads them, and its environment never
holds them). The tests start the test-only console program
``sdk-dotnet/tests/TradeSmart.LiveDriver.Offline`` (the real driver's protocol loop,
``Driver.Serve``, with a client of an ``OfflineBroker`` on loopback, so nothing can reach a
network) through the registered factory (``sdk_select.build_sdk("dotnet", ...)``: the build and
host-variable checks and the harness's ``dotnet <dll>`` command), with the dll swapped for the
offline program's. The one test of the real driver starts it as the harness does, with an empty
environment, and checks that it refuses to start. They run only where the .NET runtime is installed
(the live-sdks image) and both builds are current, and skip with that reason elsewhere. Build both
first, from ``sdk-dotnet/``: the driver with the harness's build command (``BUILD_COMMAND``
below), then the offline program with the same command on ``tests/TradeSmart.LiveDriver.Offline``.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
from collections.abc import Callable, Iterator
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest

from tests.live_orders.uat_matrix import calls, gate, sdk_select
from tests.live_orders.uat_matrix.driver_process import DriverSdk
from tests.live_orders.uat_matrix.run_group import RunGroup
from tests.unit.test_uat_matrix_driver_process import _session
from tests.unit.test_uat_matrix_safety import ACCOUNT, MATRIX_ENV, NSE, PLAN, MatrixClient
from tradesmart import OcoLeg, OrderRejectedError, OrderType

REPO = Path(__file__).resolve().parents[3]
DOTNET_ROOT = REPO / "sdk-dotnet"
DOTNET = shutil.which("dotnet")
OFFLINE_PROJECT = Path("tests", "TradeSmart.LiveDriver.Offline")
OFFLINE_DLL = Path(
    OFFLINE_PROJECT, "bin", "Release", "net10.0", "TradeSmart.LiveDriver.Offline.dll"
)
OPT_INS = ("TRADESMART_LIVE_TESTS", "TRADESMART_LIVE_ORDER_TESTS")
# The build command of the real driver, exactly as the harness names it (not incremental: an
# incremental build does not rewrite the driver dll after an implementation-only SDK change).
BUILD_COMMAND = (
    "docker compose run --rm dev dotnet build tests/TradeSmart.LiveDriver -c Release --no-restore"
    " --no-incremental"
)

# The .NET folder holds the driver; a single-language export has no such folder.
pytestmark = pytest.mark.skipif(
    not DOTNET_ROOT.is_dir(), reason="sdk-dotnet/ is not in this tree (a single-language export)"
)


def _offline_refusal() -> str | None:
    """Why the offline program's build cannot be used: the harness's own check with the dll swapped
    for the offline one and the offline project among the sources."""
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(sdk_select, "DOTNET_DRIVER_DLL", OFFLINE_DLL)
        patch.setattr(sdk_select, "DOTNET_SOURCES", (*sdk_select.DOTNET_SOURCES, OFFLINE_PROJECT))
        return sdk_select.dotnet_build_refusal(DOTNET_ROOT)


def _require(*, offline: bool) -> None:
    if DOTNET is None:
        pytest.skip("dotnet is not installed here (the live-sdks image has the .NET runtime)")
    stale = _offline_refusal() if offline else sdk_select.dotnet_build_refusal(DOTNET_ROOT)
    if stale is not None:
        pytest.skip(f"the .NET driver build is not usable here: {stale}")


def test_the_build_command_the_harness_names_is_the_ruling() -> None:
    assert sdk_select.DOTNET_BUILD_COMMAND == BUILD_COMMAND
    dll = Path("tests", "TradeSmart.LiveDriver", "bin", "Release", "net10.0")
    assert dll / "TradeSmart.LiveDriver.dll" == sdk_select.DOTNET_DRIVER_DLL
    assert sdk_select.selected_sdks({"TRADESMART_LIVE_SDKS": "dotnet"}) == ["dotnet"]


# -- end to end: the driver's protocol loop on the offline broker ---------------------------------


def _driver_environ(environ: dict[str, str]) -> dict[str, str]:
    """The mapping the driver process is started with: the session's, without the opt-ins."""
    return {k: v for k, v in environ.items() if k not in OPT_INS}


@pytest.fixture
def offline_dotnet(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> Iterator[Callable[..., gate.MatrixSession]]:
    """A factory of sessions whose .NET SDK is the offline program, started through the registered
    factory and the harness's own command (``dotnet <dll>``)."""
    _require(offline=True)
    monkeypatch.setattr(sdk_select, "DOTNET_DRIVER_DLL", OFFLINE_DLL)
    monkeypatch.setattr(sdk_select, "DOTNET_SOURCES", (*sdk_select.DOTNET_SOURCES, OFFLINE_PROJECT))
    monkeypatch.setattr(sdk_select, "RESULTS_ROOT", tmp_path / "results")
    made: list[DriverSdk] = []

    def open_session(
        client: MatrixClient, extra: dict[str, str] | None = None, *, group: RunGroup | None = None
    ) -> gate.MatrixSession:
        # PATH only so that the harness's command finds ``dotnet``, as in a real run's environment.
        environ = {
            **MATRIX_ENV,
            "TRADESMART_LIVE_SDKS": "dotnet",
            "PATH": os.environ.get("PATH", ""),
            **(extra or {}),
        }
        assert sdk_select.selected_sdks(environ) == ["dotnet"]

        def factory() -> Any:
            sdk = sdk_select.build_sdk("dotnet", client, _driver_environ(environ))  # type: ignore[arg-type]
            made.append(sdk)  # type: ignore[arg-type]
            return sdk

        return _session(
            client, tmp_path / "runs", environ=environ, sdk_name="dotnet", factory=factory,
            group=group,
        )  # fmt: skip

    yield open_session
    for sdk in made:
        sdk.close()


def _ledger(session: gate.MatrixSession) -> list[dict[str, Any]]:
    return [
        json.loads(x) for x in session.ledger.path.read_text(encoding="utf-8").splitlines() if x
    ]


def test_the_driver_process_never_holds_an_order_opt_in(
    offline_dotnet: Callable[..., gate.MatrixSession],
) -> None:
    session = offline_dotnet(MatrixClient())
    sdk: Any = session.sdk
    try:
        environ = Path(f"/proc/{sdk.process.pid}/environ")
        if not environ.exists():
            pytest.skip("no /proc here to read the driver's environment")
        names = {e.split(b"=", 1)[0] for e in environ.read_bytes().split(b"\0") if e}
        assert b"TRADESMART_LIVE_TESTS" not in names
        assert b"TRADESMART_LIVE_ORDER_TESTS" not in names
        assert b"TRADESMART_LIVE_DRIVER_RUN" in names  # the harness's nonce, echoed in the hello
    finally:
        sdk.close()
        gate.release_run_lock(session)


def test_a_place_and_a_cancel_go_through_the_dotnet_driver_and_its_wire_bodies(
    offline_dotnet: Callable[..., gate.MatrixSession],
) -> None:
    client = MatrixClient()
    session = offline_dotnet(client)
    try:
        assert session.sdk.name == "dotnet" and session.sdk.code == "n"
        assert session.sdk.client_id.upper() == ACCOUNT
        session.guard.reserve(NSE.case_id, 1)
        placed = calls.place(session, PLAN, NSE)
        assert placed.verdict == calls.ACKNOWLEDGED
        assert placed.order_id is not None and placed.order_id.strip()
        # The id is the one in the wire body, which Python parsed itself (not the driver's say-so).
        assert session.sdk.findings == []  # type: ignore[attr-defined]
        (line,) = [x for x in _ledger(session) if x.get("type") == "outcome"]
        response = line["detail"]["response"]
        assert response["http_status"] == 200
        assert response["body"]["norenordno"] == placed.order_id
        assert "uid" not in response["body"] and "actid" not in response["body"]
        cancelled = calls.cancel(session, placed.order_id, NSE)
        assert cancelled.verdict == calls.ACKNOWLEDGED
        assert client.count("place_order") == 0 and client.count("cancel_order") == 0
        hello = [x for x in _ledger(session) if x.get("type") == "driver_hello"]
        assert hello and hello[0]["sdk"] == "dotnet" and hello[0]["protocol"] == 2
        assert hello[0]["version"] == "2.2.0"
    finally:
        session.sdk.close()
        gate.release_run_lock(session)


def test_a_rejection_through_the_dotnet_driver_is_a_definite_answer_and_the_driver_goes_on(
    offline_dotnet: Callable[..., gate.MatrixSession],
) -> None:
    session = offline_dotnet(MatrixClient(), {"OFFLINE_DRIVER_DRILL": "PlaceOrder:reject"})
    try:
        session.guard.reserve(NSE.case_id, 2)
        rejected = calls.place(session, PLAN, NSE)
        assert rejected.verdict == calls.REJECTED
        assert not session.guard.stopped()
        placed = calls.place(session, PLAN, NSE)  # the drill fires once: the driver still runs
        assert placed.verdict == calls.ACKNOWLEDGED
    finally:
        session.sdk.close()
        gate.release_run_lock(session)


def test_an_ambiguous_write_through_the_dotnet_driver_is_check_the_account(
    offline_dotnet: Callable[..., gate.MatrixSession],
) -> None:
    drill = {"OFFLINE_DRIVER_DRILL": "PlaceOrder:timeoutAfterSend"}
    session = offline_dotnet(MatrixClient(), drill)
    try:
        session.guard.reserve(NSE.case_id, 1)
        outcome = calls.place(session, PLAN, NSE)
        # The SDK's own OrderStatusUnknownException crossed the protocol as the contract's
        # OrderStatusUnknownError; the referee's book (MatrixClient: empty) does not show the
        # order, so the matrix says CHECK THE ACCOUNT.
        assert outcome.check_the_account
    finally:
        session.sdk.close()
        gate.release_run_lock(session)


def test_a_modify_through_the_dotnet_driver(
    offline_dotnet: Callable[..., gate.MatrixSession],
) -> None:
    session = offline_dotnet(MatrixClient())
    try:
        session.guard.reserve(NSE.case_id, 1)
        placed = calls.place(session, PLAN, NSE)
        assert placed.order_id is not None
        modified = calls.modify(
            session, placed.order_id, NSE, exchange="NSE", tradingsymbol="ITC-EQ",
            order_type="LIMIT", product="CNC", price=Decimal("361.00"), quantity=1,
        )  # fmt: skip
        assert modified.verdict == calls.ACKNOWLEDGED
        assert modified.order_id == placed.order_id
    finally:
        session.sdk.close()
        gate.release_run_lock(session)


def test_the_dotnet_driver_is_stopped_with_its_session_and_leaves_no_process(
    offline_dotnet: Callable[..., gate.MatrixSession],
) -> None:
    session = offline_dotnet(MatrixClient())
    sdk = session.sdk
    try:
        assert sdk.process.poll() is None  # type: ignore[attr-defined]
    finally:
        sdk.close()
        gate.release_run_lock(session)
    assert sdk.process.poll() is not None  # type: ignore[attr-defined]


def test_the_real_dotnet_driver_refuses_to_start_by_hand() -> None:
    _require(offline=False)
    dll = DOTNET_ROOT / sdk_select.DOTNET_DRIVER_DLL  # the real driver, as the harness starts it
    done = subprocess.run(  # noqa: S603 - the harness's own command in a fake empty environment
        [str(DOTNET), str(dll)],
        env={},
        input=b'{"id":1,"method":"place_order","args":{}}\n',
        capture_output=True,
        timeout=60,
        check=False,
    )
    assert done.returncode == 2 and done.stdout == b""
    assert b"refusing to start" in done.stderr


SLICED = {
    "exchange": "NFO",
    "tradingsymbol": "NIFTY27NOV27C24000",
    "quantity": 3600,
    "transaction_type": "BUY",
    "product": "NRML",
    "order_type": "LIMIT",
    "price": Decimal("100.00"),
    "tag": "sdkuat-e2e-n000-1",
}


def test_a_sliced_order_through_the_dotnet_driver_is_accepted_slice_by_slice(
    offline_dotnet: Callable[..., gate.MatrixSession],
) -> None:
    session = offline_dotnet(MatrixClient())
    try:
        result = session.sdk.place_sliced_order(**SLICED, max_slices=5, max_slice_quantity=1800)
        assert result.complete and result.error is None
        assert result.slice_quantities == (1800, 1800)  # the plan's shape, inside the budget
        assert len(result.order_ids) == 2 and len(set(result.order_ids)) == 2
        assert result.placed_quantity == 3600 and result.unsent_quantity == 0
        assert session.sdk.findings == []  # type: ignore[attr-defined]
        assert not session.guard.stopped()
    finally:
        session.sdk.close()
        gate.release_run_lock(session)


def test_a_sliced_order_whose_first_slice_is_rejected_comes_back_incomplete_with_its_error(
    offline_dotnet: Callable[..., gate.MatrixSession],
) -> None:
    session = offline_dotnet(MatrixClient(), {"OFFLINE_DRIVER_DRILL": "PlaceOrder:reject"})
    try:
        result = session.sdk.place_sliced_order(**SLICED, max_slices=5, max_slice_quantity=1800)
        assert not result.complete and result.order_ids == ()
        assert result.placed_quantity == 0 and result.unsent_quantity == 3600
        assert type(result.error).__name__ == "OrderRejectedError"
    finally:
        session.sdk.close()
        gate.release_run_lock(session)


GTT_KWARGS = {
    "exchange": "NSE",
    "tradingsymbol": "ITC-EQ",
    "alert_type": "LTP_B_O",
    "trigger_value": Decimal("300"),
    "quantity": 1,
    "transaction_type": "BUY",
    "product": "CNC",
    "order_type": "LIMIT",
    "tag": "sdkuat-e2e-n000-gtt",
    "price": Decimal("300"),
    "validity": "DAY",
    "alert_validity": "GTT",
}
COVER = {**SLICED, "quantity": 75, "product": "CO", "book_loss_price": Decimal("95.00")}
OCO_KWARGS = {
    "exchange": "NSE",
    "tradingsymbol": "ITC-EQ",
    "transaction_type": "SELL",
    "quantity": 1,
    "product": "CNC",
    "stop_loss": {"trigger_value": Decimal("95"), "price": Decimal("94.5"), "order_type": "LIMIT"},
    "target": {"trigger_value": Decimal("105"), "price": Decimal("105"), "order_type": "LIMIT"},
    "validity": "DAY",
    "alert_validity": "GTT",
    "tag": "sdkuat-e2e-n000-oco",
}


def test_all_eleven_writes_go_through_the_dotnet_driver_and_pythons_parse(
    offline_dotnet: Callable[..., gate.MatrixSession],
) -> None:
    session = offline_dotnet(MatrixClient())
    sdk: Any = session.sdk
    try:
        plain = sdk.place_order(**{**PLAN, "tag": "sdkuat-e2e-n000-2"})
        assert isinstance(plain, str) and plain.strip()
        modified = sdk.modify_order(
            plain, exchange="NSE", tradingsymbol="ITC-EQ", order_type="LIMIT",
            product="CNC", price=Decimal("361.00"), quantity=1,
        )  # fmt: skip
        assert modified == plain
        assert sdk.cancel_order(plain) == plain
        sliced = sdk.place_sliced_order(**SLICED, max_slices=5, max_slice_quantity=1800)
        assert sliced.complete and len(sliced.order_ids) == 2
        cover = sdk.place_order(**{**COVER, "tag": "sdkuat-e2e-n000-3"})
        assert sdk.exit_order(cover, "CO") == cover
        alert = sdk.place_gtt(**GTT_KWARGS)
        assert isinstance(alert, str) and alert.strip()
        changed = {**GTT_KWARGS, "trigger_value": Decimal("290"), "price": Decimal("290")}
        assert sdk.modify_gtt(alert, **changed) == alert
        assert sdk.cancel_gtt(alert) == alert
        oco = sdk.place_oco(**OCO_KWARGS)
        assert isinstance(oco, str) and oco.strip()
        moved = {
            **OCO_KWARGS,
            "stop_loss": {**OCO_KWARGS["stop_loss"], "trigger_value": Decimal("96")},  # type: ignore[dict-item]
        }
        assert sdk.modify_oco(oco, **moved) == oco
        assert sdk.cancel_oco(oco) == oco
        assert sdk.findings == []  # no driver_finding: every id equals Python's own parse
        assert sdk.process.poll() is None  # the driver is still alive
        assert not session.guard.stopped()
    finally:
        sdk.close()
        gate.release_run_lock(session)


def test_an_invalid_oi_through_the_dotnet_driver_is_a_rejection_and_the_driver_goes_on(
    offline_dotnet: Callable[..., gate.MatrixSession],
) -> None:
    session = offline_dotnet(MatrixClient())
    sdk: Any = session.sdk
    try:
        oco = sdk.place_oco(**OCO_KWARGS)
        assert sdk.cancel_oco(oco) == oco
        with pytest.raises(OrderRejectedError) as caught:
            sdk.cancel_oco(oco)  # gone: the server's "Invalid Oi", decided by the stat alone
        assert isinstance(caught.value.raw, dict) and caught.value.raw.get("stat") == "Invalid Oi"
        assert sdk.process.poll() is None
        assert not session.guard.stopped()
    finally:
        sdk.close()
        gate.release_run_lock(session)


@pytest.mark.parametrize(
    ("drill", "send"),
    [
        ("PlaceOrder:reject", lambda s: s.place_order(**{**PLAN, "tag": "sdkuat-e2e-n000-4"})),
        ("PlaceGTTOrder:reject", lambda s: s.place_gtt(**GTT_KWARGS)),
    ],
)
def test_a_rejection_reaches_the_harness_as_the_python_error_with_its_raw_body(
    offline_dotnet: Callable[..., gate.MatrixSession], drill: str, send: Callable[[Any], Any]
) -> None:
    session = offline_dotnet(MatrixClient(), {"OFFLINE_DRIVER_DRILL": drill})
    sdk: Any = session.sdk
    try:
        with pytest.raises(OrderRejectedError) as caught:
            send(sdk)
        assert isinstance(caught.value.raw, dict) and caught.value.raw.get("stat") == "Not_Ok"
        assert caught.value.emsg
        assert sdk.process.poll() is None  # a definite answer: the driver still runs
        assert not session.guard.stopped()
    finally:
        sdk.close()
        gate.release_run_lock(session)


def test_oco_legs_as_the_matrix_builds_them_go_through_the_dotnet_driver(
    offline_dotnet: Callable[..., gate.MatrixSession],
) -> None:
    """The matrix's OCO cases pass ``OcoLeg`` models: they reach the .NET driver as the
    protocol's leg objects (wire order-type codes, prices as strings) and are accepted."""
    session = offline_dotnet(MatrixClient())
    sdk: Any = session.sdk
    legs = {
        "stop_loss": OcoLeg(trigger_value=Decimal("95"), price=Decimal("94.5")),
        "target": OcoLeg(
            trigger_value=Decimal("105"),
            price=Decimal("104"),
            order_type=OrderType.SL,
            trigger_price=Decimal("105"),
        ),
    }
    try:
        alert = sdk.place_oco(**{**OCO_KWARGS, **legs, "alert_validity": "DAY"})
        assert isinstance(alert, str) and alert.strip()
        assert sdk.cancel_oco(alert) == alert
        assert sdk.findings == [] and sdk.process.poll() is None
    finally:
        sdk.close()
        gate.release_run_lock(session)
