"""The Java driver in the matrix: the offline end-to-end check of the driver seam.

Everything is offline. Every environment is a mapping given to the code under test: no real
``TRADESMART_LIVE_*`` variable is read or set, no account exists, no order is placed. The tests
start the Java driver that the ``sdk-java`` driver profile built (``target/classes``,
``target/driver-classes`` and the runtime jars of ``target/driver.classpath``) through the
registered factory (``sdk_select.build_sdk("java", ...)``: the build checks, the exact command and
its log flags), with the main class swapped for ``DriverOffline``: the same program on the offline
broker's in-memory transport, compiled into the same folder, so nothing can reach a network. The
one test that starts the real ``Driver`` resolves its host name from a hosts file and talks to a
loopback server only. They run only where a JDK is installed (the live-sdks image) and the driver
build is current, and skip with that reason elsewhere.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import threading
import zipfile
from collections.abc import Callable, Iterator
from decimal import Decimal
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import pytest

from tests.live_orders.uat_matrix import calls, gate, sdk_select
from tests.live_orders.uat_matrix.driver_process import DRIVER_RUN_ENV, DriverSdk
from tests.live_orders.uat_matrix.run_group import RunGroup
from tests.unit.test_uat_matrix_driver_process import _session
from tests.unit.test_uat_matrix_safety import ACCOUNT, MATRIX_ENV, NSE, PLAN, MatrixClient
from tradesmart import OcoLeg, OrderRejectedError, OrderType

REPO = Path(__file__).resolve().parents[3]
JAVA_ROOT = REPO / "sdk-java"
JAVA = shutil.which("java")
OFFLINE_DRIVER_CLASS = "in.tradesmartonline.sdk.liveorders.DriverOffline"
SYNTHETIC_TOKEN = "synthetic-access-token-java-e2e-0001"

# The Java repository holds the driver; the Python-only export has no such folder.
pytestmark = pytest.mark.skipif(
    not JAVA_ROOT.is_dir(), reason="sdk-java/ is not in this tree (the Python-only export)"
)


def _unusable() -> str | None:
    """Why the built Java driver cannot run here, or ``None``."""
    if JAVA is None:
        return "java is not installed here (the live-sdks image has it)"
    stale = sdk_select.java_build_refusal(JAVA_ROOT)
    if stale is not None:
        return f"the Java driver build is not usable here: {stale}"
    return None


def _require_build() -> None:
    reason = _unusable()
    if reason is not None:
        pytest.skip(reason)


# -- the build the harness runs -------------------------------------------------------------------


def _classpath_entries() -> list[str]:
    text = (JAVA_ROOT / sdk_select.JAVA_CLASSPATH_FILE).read_text(encoding="utf-8")
    return [e.strip() for e in text.split(os.pathsep) if e.strip()]  # as the harness reads it


def test_the_driver_build_is_the_driver_package_alone_on_the_runtime_jars() -> None:
    _require_build()
    folder = JAVA_ROOT / sdk_select.JAVA_DRIVER_CLASSES
    files = sorted(p.relative_to(folder).as_posix() for p in folder.rglob("*") if p.is_file())
    assert files, "target/driver-classes is empty"
    for name in files:  # the liveorders classes and nothing else: no resources, no services
        assert re.fullmatch(
            r"in/tradesmartonline/sdk/liveorders/Driver[A-Za-z$0-9]*\.class", name
        ), name
    assert "in/tradesmartonline/sdk/liveorders/Driver.class" in files
    assert "in/tradesmartonline/sdk/liveorders/DriverProtocol.class" in files
    entries = _classpath_entries()
    names = sorted(re.sub(r"-[0-9][^/]*\.jar$", "", Path(e).name) for e in entries)
    assert names == ["jspecify", "slf4j-api"], entries  # the runtime scope: never a test jar
    for entry in entries:
        assert Path(entry).is_absolute() and Path(entry).is_file(), entry
        with zipfile.ZipFile(entry) as jar:
            manifest = jar.read("META-INF/MANIFEST.MF").decode("utf-8", "replace")
        # A manifest Class-Path would pull jars onto the driver's classpath that nothing scanned.
        assert not re.search(r"^Class-Path:", manifest, re.M | re.I), entry


def test_the_registered_command_is_the_harness_command() -> None:
    _require_build()
    command = sdk_select.java_command(JAVA_ROOT)
    error_file = sdk_select.RESULTS_ROOT / "driver-stderr" / "hs_err_%p.log"
    assert command[:6] == [
        "java",
        "-Xlog:disable",
        "-Xlog:all=warning:stderr",
        "-XX:+DisplayVMOutputToStderr",
        f"-XX:ErrorFile={error_file}",
        "-cp",
    ]
    assert command[-1] == "in.tradesmartonline.sdk.liveorders.Driver"
    parts = command[6].split(os.pathsep)
    assert parts[:2] == [
        str(JAVA_ROOT / "target" / "classes"),
        str(JAVA_ROOT / "target" / "driver-classes"),
    ]
    assert parts[2:] == _classpath_entries()
    assert "test-classes" not in command[6]


# -- end to end: the driver program on the offline broker -----------------------------------------


@pytest.fixture
def offline_java(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Iterator[Callable[..., Any]]:
    """A factory of sessions whose Java SDK is the built driver program on the offline broker
    (``DriverOffline``), started through the registered factory and the harness's own command."""
    _require_build()
    monkeypatch.setattr(sdk_select, "JAVA_DRIVER_CLASS", OFFLINE_DRIVER_CLASS)
    monkeypatch.setattr(sdk_select, "RESULTS_ROOT", tmp_path / "results")
    made: list[DriverSdk] = []

    def open_session(
        client: MatrixClient, extra: dict[str, str] | None = None, *, group: RunGroup | None = None
    ) -> gate.MatrixSession:
        # PATH only so that the harness's command finds ``java``, as in a real run's environment.
        environ = {**MATRIX_ENV, "PATH": os.environ.get("PATH", ""), **(extra or {})}

        def factory() -> Any:
            sdk = sdk_select.build_sdk("java", client, environ)  # type: ignore[arg-type]
            made.append(sdk)  # type: ignore[arg-type]
            return sdk

        return _session(
            client, tmp_path / "runs", environ=environ, sdk_name="java", factory=factory,
            group=group,
        )  # fmt: skip

    yield open_session
    for sdk in made:
        sdk.close()


def _ledger(session: gate.MatrixSession) -> list[dict[str, Any]]:
    return [
        json.loads(x) for x in session.ledger.path.read_text(encoding="utf-8").splitlines() if x
    ]


def test_a_place_and_a_cancel_go_through_the_java_driver_and_its_wire_bodies(
    offline_java: Callable[..., gate.MatrixSession],
) -> None:
    client = MatrixClient()
    session = offline_java(client)
    try:
        assert session.sdk.name == "java" and session.sdk.code == "v"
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
        assert hello and hello[0]["sdk"] == "java" and hello[0]["protocol"] == 2
    finally:
        session.sdk.close()
        gate.release_run_lock(session)


def test_a_rejection_through_the_java_driver_is_a_definite_answer_and_the_driver_goes_on(
    offline_java: Callable[..., gate.MatrixSession],
) -> None:
    session = offline_java(MatrixClient(), {"OFFLINE_DRIVER_DRILL": "PlaceOrder:reject"})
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


def test_an_ambiguous_write_through_the_java_driver_is_check_the_account(
    offline_java: Callable[..., gate.MatrixSession],
) -> None:
    session = offline_java(MatrixClient(), {"OFFLINE_DRIVER_DRILL": "PlaceOrder:timeoutAfterSend"})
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


def test_a_modify_through_the_java_driver(offline_java: Callable[..., gate.MatrixSession]) -> None:
    session = offline_java(MatrixClient())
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


def test_the_java_driver_is_stopped_with_its_session_and_leaves_no_process(
    offline_java: Callable[..., gate.MatrixSession],
) -> None:
    session = offline_java(MatrixClient())
    sdk = session.sdk
    try:
        assert sdk.process.poll() is None  # type: ignore[attr-defined]
    finally:
        sdk.close()
        gate.release_run_lock(session)
    assert sdk.process.poll() is not None  # type: ignore[attr-defined]


def test_the_java_driver_refuses_to_start_by_hand() -> None:
    _require_build()
    command = sdk_select.java_command(JAVA_ROOT)  # the real Driver, as the harness starts it
    done = subprocess.run(  # noqa: S603 - the harness's own command in a fake empty environment
        [str(JAVA), *command[1:]],
        env={},
        input=b"",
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
    "tag": "sdkuat-e2e-v000-1",
}


def test_a_sliced_order_through_the_java_driver_is_accepted_slice_by_slice(
    offline_java: Callable[..., gate.MatrixSession],
) -> None:
    session = offline_java(MatrixClient())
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
    offline_java: Callable[..., gate.MatrixSession],
) -> None:
    session = offline_java(MatrixClient(), {"OFFLINE_DRIVER_DRILL": "PlaceOrder:reject"})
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
    "tag": "sdkuat-e2e-v000-gtt",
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
    "tag": "sdkuat-e2e-v000-oco",
}


def test_all_eleven_writes_go_through_the_java_driver_and_pythons_parse(
    offline_java: Callable[..., gate.MatrixSession],
) -> None:
    session = offline_java(MatrixClient())
    sdk: Any = session.sdk
    try:
        plain = sdk.place_order(**{**PLAN, "tag": "sdkuat-e2e-v000-2"})
        assert isinstance(plain, str) and plain.strip()
        modified = sdk.modify_order(
            plain, exchange="NSE", tradingsymbol="ITC-EQ", order_type="LIMIT",
            product="CNC", price=Decimal("361.00"), quantity=1,
        )  # fmt: skip
        assert modified == plain
        assert sdk.cancel_order(plain) == plain
        sliced = sdk.place_sliced_order(**SLICED, max_slices=5, max_slice_quantity=1800)
        assert sliced.complete and len(sliced.order_ids) == 2
        cover = sdk.place_order(**{**COVER, "tag": "sdkuat-e2e-v000-3"})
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


@pytest.mark.parametrize(
    ("drill", "send"),
    [
        ("PlaceOrder:reject", lambda s: s.place_order(**{**PLAN, "tag": "sdkuat-e2e-v000-4"})),
        ("PlaceGTTOrder:reject", lambda s: s.place_gtt(**GTT_KWARGS)),
    ],
)
def test_a_rejection_reaches_the_harness_as_the_python_error_with_its_raw_body(
    offline_java: Callable[..., gate.MatrixSession], drill: str, send: Callable[[Any], Any]
) -> None:
    session = offline_java(MatrixClient(), {"OFFLINE_DRIVER_DRILL": drill})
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


def test_oco_legs_as_the_matrix_builds_them_go_through_the_java_driver(
    offline_java: Callable[..., gate.MatrixSession],
) -> None:
    """The matrix's OCO cases pass ``OcoLeg`` models: they reach the Java driver as the
    protocol's leg objects (wire order-type codes, prices as strings) and are accepted."""
    session = offline_java(MatrixClient())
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


# -- the real driver on the harness's exact command: the built-in resolver ------------------------


class _Probe(BaseHTTPRequestHandler):
    """Answers every POST with a ``UserDetails`` body and records the request (loopback only)."""

    seen: list[dict[str, Any]] = []

    def do_POST(self) -> None:  # noqa: N802 - the http.server hook name
        length = int(self.headers.get("Content-Length") or 0)
        body = self.rfile.read(length)
        _Probe.seen.append(
            {
                "path": self.path,
                "authorization": self.headers.get("Authorization"),
                "host": self.headers.get("Host"),
                "body": body,
            }
        )
        reply = json.dumps(
            {
                "request_time": "10:00:00 27-11-2026",
                "stat": "Ok",
                "uname": "Driver Probe",
                "uid": ACCOUNT,
                "actid": ACCOUNT,
            }
        ).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(reply)))
        self.end_headers()
        self.wfile.write(reply)

    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002 - the base signature
        return


def test_the_harness_command_resolves_a_non_loopback_name_with_the_built_in_resolver(
    tmp_path: Path,
) -> None:
    """The exact command the harness runs (the real ``Driver``, the driver classpath) resolves a
    host name that is not a loopback name: the SDK tests' loopback-only resolver is not on it. The
    name is resolved from a hosts file (``jdk.net.hosts.file``, given to the launcher through
    ``JDK_JAVA_OPTIONS``, which only this test sets: the harness refuses it), so no DNS query is
    made, and it names the loopback address of a local server: nothing leaves the machine."""
    _require_build()
    _Probe.seen = []
    server = ThreadingHTTPServer(("127.0.0.1", 0), _Probe)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        port = server.server_address[1]
        hosts = tmp_path / "hosts"
        hosts.write_text("127.0.0.1 driver-probe.test\n", encoding="utf-8")
        env = {
            DRIVER_RUN_ENV: "nonce-java-resolver-check-0001",
            "TRADESMART_LIVE_TESTS": "1",
            "TRADESMART_LIVE_ORDER_TESTS": "1",
            "TRADESMART_CLIENT_ID": ACCOUNT,
            "TRADESMART_ACCESS_TOKEN": SYNTHETIC_TOKEN,
            "TRADESMART_BASE_URL": f"http://driver-probe.test:{port}/NorenWClientAPIv2",
            "HOME": str(tmp_path),
            "XDG_CONFIG_HOME": str(tmp_path / "config"),
            "PATH": os.environ.get("PATH", ""),
            "JDK_JAVA_OPTIONS": f"-Djdk.net.hosts.file={hosts}",
        }
        command = sdk_select.java_command(JAVA_ROOT)
        assert command[-1] == sdk_select.JAVA_DRIVER_CLASS  # the real driver, not the offline one
        done = subprocess.run(  # noqa: S603 - the harness's own command, a fake environment
            command,
            env=env,
            input=b'{"id":1,"method":"profile","args":{}}\n',
            capture_output=True,
            timeout=120,
            check=False,
        )
    finally:
        server.shutdown()
        server.server_close()
    assert done.returncode == 0, done.stderr.decode("utf-8", "replace")
    lines = done.stdout.decode("ascii").splitlines()
    assert len(lines) == 2  # the handshake and the one reply: nothing else on stdout
    hello = json.loads(lines[0])["hello"]
    assert hello["sdk"] == "java" and hello["environment"] == "production"
    reply = json.loads(lines[1])
    assert reply["id"] == 1 and "result" in reply, reply
    assert reply["result"]["uname"] == "Driver Probe"
    assert ACCOUNT not in lines[1]  # account ids leave only in the handshake
    (seen,) = _Probe.seen  # exactly one request reached the server
    assert seen["path"].endswith("/NorenWClientAPIv2/UserDetails")
    assert seen["authorization"] == f"Bearer {SYNTHETIC_TOKEN}"
    assert seen["host"] == f"driver-probe.test:{port}"
    assert SYNTHETIC_TOKEN.encode() not in done.stderr
