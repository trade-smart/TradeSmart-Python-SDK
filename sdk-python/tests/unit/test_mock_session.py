"""The mock-session switch, the matrix gate in mock mode and the limits preflight, offline.

Mock mode (``tests/live_orders/mock_session.py``; the owner-approved design of 2026-11-13): the
UAT matrix on the **production** server during an exchange mock trading session, only when
``TRADESMART_LIVE_MOCK_SESSION`` is
today's IST date, today is a Saturday, Sunday or a listed holiday, the typed phrase
``TRADESMART_LIVE_MOCK_CONFIRM`` matches exactly, the REST host is exactly the production host,
``TRADESMART_ENV`` is unset or ``production`` and ``TRADESMART_LIVE_ORDER_FUNDED`` is not set.
Fixed dates only: 2026-11-14 is a Saturday, 2026-11-15 a Sunday, 2026-11-16 a Monday.
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from datetime import UTC, date, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import pytest

from tests.live_orders import mock_session, safety
from tests.live_orders.safety import Refusal
from tests.live_orders.uat_matrix import gate
from tests.live_orders.uat_matrix.record import Recorder
from tests.unit.test_uat_matrix_safety import (
    ACCOUNT,
    MATRIX_ENV,
    PRODUCTION_URL,
    UAT_ENV,
    UAT_URL,
    FakeTime,
    MatrixClient,
)
from tradesmart import ClientConfig
from tradesmart.models.base import IST

SATURDAY = date(2026, 11, 14)
SUNDAY = date(2026, 11, 15)
MONDAY = date(2026, 11, 16)
SESSION = "TRADESMART_LIVE_MOCK_SESSION"
CONFIRM = "TRADESMART_LIVE_MOCK_CONFIRM"
FUNDED = "TRADESMART_LIVE_ORDER_FUNDED"
SWITCH = {SESSION: "2026-11-14", CONFIRM: "mock session 2026-11-14"}
MOCK_ENV = {
    "TRADESMART_LIVE_TESTS": "1",
    "TRADESMART_LIVE_ORDER_TESTS": "1",
    "TRADESMART_LIVE_ORDER_ACCOUNT": ACCOUNT,
    **SWITCH,
}
MOCK_MATRIX_ENV = {**MOCK_ENV, "TRADESMART_LIVE_ORDER_UAT_MATRIX": "1"}
SAT_MORNING = datetime(2026, 11, 14, 9, 30, tzinfo=IST)


def _env(**changes: str | None) -> dict[str, str]:
    env = dict(SWITCH)
    for name, value in changes.items():
        if value is None:
            env.pop(name, None)
        else:
            env[name] = value
    return env


def _switch(day: str, **extra: str) -> dict[str, str]:
    return {SESSION: day, CONFIRM: f"mock session {day}", **extra}


# -- the switch ---------------------------------------------------------------------------------


def test_the_holiday_list_is_empty() -> None:
    assert frozenset() == mock_session.MOCK_SESSION_HOLIDAYS


def test_the_production_host_is_the_sdk_default_host() -> None:
    assert urlsplit(ClientConfig().base_url).hostname == mock_session.PRODUCTION_HOST
    assert mock_session.PRODUCTION_HOST == safety.PRODUCTION_HOST


@pytest.mark.parametrize(
    ("environ", "today"),
    [
        pytest.param(SWITCH, SATURDAY, id="saturday"),
        pytest.param(_switch("2026-11-15"), SUNDAY, id="sunday"),
        pytest.param({**SWITCH, "TRADESMART_ENV": "production"}, SATURDAY, id="env-production"),
        pytest.param(
            {SESSION: " 2026-11-14\n", CONFIRM: "\t mock session 2026-11-14  "},
            SATURDAY,
            id="surrounding-whitespace",
        ),
    ],
)
def test_the_switch_passes(environ: dict[str, str], today: date) -> None:
    assert mock_session.refusal(environ, today, PRODUCTION_URL) is None


@pytest.mark.parametrize(
    ("environ", "today", "url", "named"),
    [
        pytest.param(SWITCH, SUNDAY, PRODUCTION_URL, "today", id="date-not-today"),
        pytest.param(_switch("2026-11-15"), SATURDAY, PRODUCTION_URL, "today", id="tomorrow"),
        pytest.param(_switch("2026-11-16"), MONDAY, PRODUCTION_URL, "weekday", id="weekday"),
        pytest.param(SWITCH, SATURDAY, UAT_URL, "production host", id="uat-host"),
        pytest.param(
            SWITCH,
            SATURDAY,
            "https://v2api.tradesmartonline.in.evil.test/NorenWClientAPIv2",
            "production host",
            id="host-starts-with-production",
        ),
        pytest.param(
            SWITCH,
            SATURDAY,
            "https://uat.v2api.tradesmartonline.in/NorenWClientAPIv2",
            "production host",
            id="host-contains-production",
        ),
        pytest.param(
            SWITCH,
            SATURDAY,
            "https://someone@v2api.tradesmartonline.in/NorenWClientAPIv2",
            "production host",
            id="user-info",
        ),
        pytest.param(SWITCH, SATURDAY, "not a url", "production host", id="not-a-url"),
        pytest.param(
            _env(TRADESMART_ENV="uat"), SATURDAY, PRODUCTION_URL, "TRADESMART_ENV", id="env-uat"
        ),  # fmt: skip
        pytest.param(
            _env(TRADESMART_ENV="staging"),
            SATURDAY,
            PRODUCTION_URL,
            "TRADESMART_ENV",
            id="env-staging",
        ),  # fmt: skip
        pytest.param(
            _env(TRADESMART_LIVE_ORDER_FUNDED="1"), SATURDAY, PRODUCTION_URL, FUNDED, id="funded-1"
        ),  # fmt: skip
        pytest.param(
            _env(TRADESMART_LIVE_ORDER_FUNDED="0"), SATURDAY, PRODUCTION_URL, FUNDED, id="funded-0"
        ),  # fmt: skip
        pytest.param(
            _env(TRADESMART_LIVE_ORDER_FUNDED=""),
            SATURDAY,
            PRODUCTION_URL,
            FUNDED,
            id="funded-empty",
        ),  # fmt: skip
        pytest.param(
            _env(TRADESMART_LIVE_MOCK_CONFIRM=None),
            SATURDAY,
            PRODUCTION_URL,
            CONFIRM,
            id="phrase-missing",
        ),  # fmt: skip
        pytest.param(
            _env(TRADESMART_LIVE_MOCK_CONFIRM=""),
            SATURDAY,
            PRODUCTION_URL,
            CONFIRM,
            id="phrase-empty",
        ),  # fmt: skip
        pytest.param(
            _env(TRADESMART_LIVE_MOCK_CONFIRM="Mock session 2026-11-14"),
            SATURDAY,
            PRODUCTION_URL,
            CONFIRM,
            id="phrase-case",
        ),  # fmt: skip
        pytest.param(
            _env(TRADESMART_LIVE_MOCK_CONFIRM="MOCK SESSION 2026-11-14"),
            SATURDAY,
            PRODUCTION_URL,
            CONFIRM,
            id="phrase-upper",
        ),  # fmt: skip
        pytest.param(
            _env(TRADESMART_LIVE_MOCK_CONFIRM="mock session 2026-11-15"),
            SATURDAY,
            PRODUCTION_URL,
            CONFIRM,
            id="phrase-wrong-date",
        ),  # fmt: skip
        pytest.param(
            _env(TRADESMART_LIVE_MOCK_CONFIRM="mock  session 2026-11-14"),
            SATURDAY,
            PRODUCTION_URL,
            CONFIRM,
            id="phrase-inner-space",
        ),  # fmt: skip
        pytest.param(
            _env(TRADESMART_LIVE_MOCK_CONFIRM="mock session  2026-11-14"),
            SATURDAY,
            PRODUCTION_URL,
            CONFIRM,
            id="phrase-inner-space-2",
        ),  # fmt: skip
        pytest.param(
            _env(TRADESMART_LIVE_MOCK_CONFIRM="mock session 2026-11-14."),
            SATURDAY,
            PRODUCTION_URL,
            CONFIRM,
            id="phrase-trailing-dot",
        ),  # fmt: skip
        pytest.param(
            _env(TRADESMART_LIVE_MOCK_SESSION=None),
            SATURDAY,
            PRODUCTION_URL,
            SESSION,
            id="date-missing",
        ),  # fmt: skip
        pytest.param(
            _env(TRADESMART_LIVE_MOCK_SESSION=""),
            SATURDAY,
            PRODUCTION_URL,
            SESSION,
            id="date-empty",
        ),  # fmt: skip
        pytest.param(
            _env(TRADESMART_LIVE_MOCK_SESSION="2026-11-31"),
            SATURDAY,
            PRODUCTION_URL,
            SESSION,
            id="date-impossible",
        ),  # fmt: skip
        pytest.param(
            _env(TRADESMART_LIVE_MOCK_SESSION="14-11-2026"),
            SATURDAY,
            PRODUCTION_URL,
            SESSION,
            id="date-day-first",
        ),  # fmt: skip
        pytest.param(
            _env(TRADESMART_LIVE_MOCK_SESSION="20261114"),
            SATURDAY,
            PRODUCTION_URL,
            SESSION,
            id="date-basic-format",
        ),  # fmt: skip
        pytest.param(
            _env(TRADESMART_LIVE_MOCK_SESSION="2026-11-14T00:00"),
            SATURDAY,
            PRODUCTION_URL,
            SESSION,
            id="date-with-time",
        ),  # fmt: skip
        pytest.param(
            _env(TRADESMART_LIVE_MOCK_SESSION="2026 -11-14"),
            SATURDAY,
            PRODUCTION_URL,
            SESSION,
            id="date-inner-space",
        ),  # fmt: skip
        pytest.param(
            _env(TRADESMART_LIVE_MOCK_SESSION="２０２６-11-14"),
            SATURDAY,
            PRODUCTION_URL,
            SESSION,
            id="date-non-ascii-digits",
        ),  # fmt: skip
    ],
)
def test_the_switch_is_refused_naming_the_check(
    environ: dict[str, str], today: date, url: str, named: str
) -> None:
    reason = mock_session.refusal(environ, today, url)
    assert reason is not None and named in reason


def test_a_listed_holiday_passes(monkeypatch: pytest.MonkeyPatch) -> None:
    environ = _switch("2026-11-16")
    assert mock_session.refusal(environ, MONDAY, PRODUCTION_URL) is not None
    monkeypatch.setattr(mock_session, "MOCK_SESSION_HOLIDAYS", frozenset({MONDAY}))
    assert mock_session.refusal(environ, MONDAY, PRODUCTION_URL) is None


@pytest.mark.parametrize(
    ("environ", "expected"),
    [
        ({}, False),
        ({"TRADESMART_ENV": "uat"}, False),
        ({SESSION: "2026-11-14"}, True),
        ({SESSION: ""}, True),
        ({SESSION: "nonsense"}, True),
        ({CONFIRM: "mock session 2026-11-14"}, True),  # a half-set switch is a mistake: refused
    ],
)
def test_requested_means_any_part_of_the_switch_is_present(
    environ: dict[str, str], expected: bool
) -> None:
    assert mock_session.requested(environ) is expected


def test_switch_date_is_the_parsed_date_or_none() -> None:
    assert mock_session.switch_date(SWITCH) == SATURDAY
    assert mock_session.switch_date({SESSION: " 2026-11-14 "}) == SATURDAY
    assert mock_session.switch_date({SESSION: "14-11-2026"}) is None
    assert mock_session.switch_date({}) is None


# -- the matrix gate ----------------------------------------------------------------------------


@pytest.mark.parametrize("tier", [gate.SMOKE, gate.FULL])
def test_the_gate_opens_production_with_a_valid_switch(tier: str) -> None:
    env = MOCK_MATRIX_ENV if tier == gate.FULL else MOCK_ENV
    assert gate.gate_refusal(env, PRODUCTION_URL, tier, today=SATURDAY) is None


def test_the_full_tier_still_needs_the_matrix_opt_in_in_mock_mode() -> None:
    reason = gate.gate_refusal(MOCK_ENV, PRODUCTION_URL, gate.FULL, today=SATURDAY)
    assert reason is not None and "TRADESMART_LIVE_ORDER_UAT_MATRIX=1" in reason


@pytest.mark.parametrize(
    "env",
    [
        {k: v for k, v in MOCK_ENV.items() if k != "TRADESMART_LIVE_ORDER_TESTS"},
        {k: v for k, v in MOCK_ENV.items() if k != "TRADESMART_LIVE_TESTS"},
        {**MOCK_ENV, "PYTEST_XDIST_WORKER": "gw0"},
    ],
)
def test_the_order_opt_ins_still_apply_in_mock_mode(env: dict[str, str]) -> None:
    assert gate.gate_refusal(env, PRODUCTION_URL, gate.SMOKE, today=SATURDAY) is not None


def test_the_gate_refuses_production_without_the_switch_as_today() -> None:
    env = {k: v for k, v in MOCK_ENV.items() if k not in SWITCH}
    reason = gate.gate_refusal(env, PRODUCTION_URL, gate.SMOKE, today=SATURDAY)
    assert reason is not None and "production host" in reason and "UAT only" in reason


@pytest.mark.parametrize(
    ("env", "url"),
    [
        pytest.param({**UAT_ENV, **SWITCH}, UAT_URL, id="uat-env-and-host"),
        pytest.param({**MOCK_ENV, "TRADESMART_ENV": "uat"}, PRODUCTION_URL, id="uat-env"),
        pytest.param(MOCK_ENV, UAT_URL, id="uat-host"),
        pytest.param({**UAT_ENV, CONFIRM: "mock session 2026-11-14"}, UAT_URL, id="phrase-only"),
    ],
)
def test_the_switch_on_a_uat_run_is_refused(env: dict[str, str], url: str) -> None:
    assert gate.gate_refusal(env, url, gate.SMOKE, today=SATURDAY) is not None


def test_the_gate_refuses_the_switch_on_a_weekday() -> None:
    env = {**MOCK_ENV, **_switch("2026-11-16")}
    reason = gate.gate_refusal(env, PRODUCTION_URL, gate.SMOKE, today=MONDAY)
    assert reason is not None and "weekday" in reason


def test_the_collection_gate_uses_the_production_default_host() -> None:
    assert gate.collection_refusal(MOCK_ENV, gate.SMOKE, today=SATURDAY) is None
    elsewhere = {**MOCK_ENV, "TRADESMART_BASE_URL": "https://example.test/NorenWClientAPIv2"}
    reason = gate.collection_refusal(elsewhere, gate.SMOKE, today=SATURDAY)
    assert reason is not None and "production host" in reason
    assert gate.collection_refusal(MOCK_ENV, gate.SMOKE, today=MONDAY) is not None


# -- the matrix session -------------------------------------------------------------------------


def _session(
    client: MatrixClient,
    tmp_path: Path,
    environ: Mapping[str, str] = MOCK_ENV,
    now: datetime = SAT_MORNING,
) -> gate.MatrixSession:
    t = FakeTime()
    return gate.matrix_session(
        environ,
        client,  # type: ignore[arg-type]
        root=tmp_path,
        now=now,
        sleep=t.sleep,
        clock=t.clock,
    )


def _prod() -> MatrixClient:
    return MatrixClient(base_url=PRODUCTION_URL)


def test_a_mock_session_opens_on_production_with_mock_and_not_uat(tmp_path: Path) -> None:
    client = _prod()
    session = _session(client, tmp_path)
    assert session.mock is True and session.uat is False
    assert session.mock_date == SATURDAY
    assert session.uat_quote_pacer() is None
    # read-only calls only: the account, the limits preflight, the open-order invariant
    assert [name for name, _ in client.calls] == ["profile", "margins", "orders"]


def test_the_mock_preflight_runs_with_the_mock_minimum_before_any_order(tmp_path: Path) -> None:
    client = _prod()
    at_minimum = str(safety.MOCK_MIN_LIMIT)
    client.limits = {"stat": "Ok", "cash": at_minimum, "turnoverlmt": at_minimum,
                     "pendordvallmt": at_minimum}  # fmt: skip
    session = _session(client, tmp_path)
    run = json.loads((session.run_dir / "run.json").read_text(encoding="utf-8"))
    assert run["mock_preflight"]["minimum"] == str(safety.MOCK_MIN_LIMIT)
    assert run["mock_preflight"]["passed"] is True
    assert "uat_preflight" not in run
    lines = [json.loads(x) for x in session.ledger.path.read_text(encoding="utf-8").splitlines()]
    assert any(line.get("type") == "mock_preflight" for line in lines)


@pytest.mark.parametrize("field", ["cash", "turnoverlmt", "pendordvallmt"])
def test_the_mock_preflight_below_the_minimum_refuses_with_no_order_call(
    tmp_path: Path, field: str
) -> None:
    client = _prod()
    below = str(safety.MOCK_MIN_LIMIT - Decimal("0.01"))
    client.limits = {**client.limits, field: below}
    with pytest.raises(Refusal) as caught:
        _session(client, tmp_path)
    assert field in caught.value.reason and "mock-session preflight" in caught.value.reason
    assert [name for name, _ in client.calls] == ["profile", "margins"]
    assert list(tmp_path.iterdir()) == []


def test_run_file_and_ledger_carry_the_mock_environment_and_date(tmp_path: Path) -> None:
    session = _session(_prod(), tmp_path)
    text = (session.run_dir / "run.json").read_text(encoding="utf-8")
    run = json.loads(text)
    assert run["environment"] == "production-mock"
    assert run["mock_session"] == "2026-11-14"
    assert run["trading_day"] == "2026-11-14"
    assert ACCOUNT not in text
    lines = [json.loads(x) for x in session.ledger.path.read_text(encoding="utf-8").splitlines()]
    [note] = [line for line in lines if line.get("type") == "mock_session"]
    assert note["environment"] == "production-mock" and note["mock_session"] == "2026-11-14"


def test_every_record_of_a_mock_run_carries_the_environment_and_date(tmp_path: Path) -> None:
    session = _session(_prod(), tmp_path)
    assert session.record_fields() == {
        "environment": "production-mock",
        "mock_session": "2026-11-14",
    }
    recorder = Recorder(session.run_dir, run_id=session.run_id)
    written = recorder.write({"case_id": "x", "environment": "spoofed"})
    assert written["environment"] == "production-mock"
    assert written["mock_session"] == "2026-11-14"


def test_a_uat_session_is_not_mock_and_its_records_are_unchanged(tmp_path: Path) -> None:
    t = FakeTime()
    session = gate.matrix_session(
        MATRIX_ENV, MatrixClient(), root=tmp_path,  # type: ignore[arg-type]
        now=datetime(2026, 11, 13, 10, 0, tzinfo=IST), sleep=t.sleep, clock=t.clock,
    )  # fmt: skip
    assert session.mock is False and session.uat is True and session.mock_date is None
    assert session.record_fields() == {}
    assert session.mock_refusal() is None
    written = Recorder(session.run_dir, run_id=session.run_id).write({"case_id": "x"})
    assert "mock_session" not in written and "environment" not in written


def test_a_production_session_without_the_switch_is_refused_before_any_call(
    tmp_path: Path,
) -> None:
    client = _prod()
    env = {k: v for k, v in MOCK_ENV.items() if k not in SWITCH}
    with pytest.raises(Refusal, match="production host"):
        _session(client, tmp_path, env)
    assert client.calls == [] and list(tmp_path.iterdir()) == []


@pytest.mark.parametrize(
    ("env", "now"),
    [
        pytest.param(
            {**MOCK_ENV, **_switch("2026-11-16")},
            datetime(2026, 11, 16, 10, 0, tzinfo=IST),
            id="weekday",
        ),  # fmt: skip
        pytest.param(MOCK_ENV, datetime(2026, 11, 14, 19, 0, tzinfo=UTC), id="ist-is-sunday"),
        pytest.param({**MOCK_ENV, FUNDED: "0"}, SAT_MORNING, id="funded-0"),
        pytest.param(
            {**MOCK_ENV, "TRADESMART_LIVE_ORDER_UAT_IGNORE_OPEN": "abc"},
            SAT_MORNING,
            id="ignore-open-must-be-order-numbers",
        ),  # fmt: skip
    ],
)
def test_a_failed_switch_refuses_the_session_before_any_call(
    tmp_path: Path, env: dict[str, str], now: datetime
) -> None:
    client = _prod()
    with pytest.raises(Refusal):
        _session(client, tmp_path, env, now=now)
    assert client.calls == [] and list(tmp_path.iterdir()) == []


def test_a_mock_session_carries_named_ignored_orders(tmp_path: Path) -> None:
    # Owner, 14 Nov 2026: orders the API still lists as open after a cancel may be named.
    env = {**MOCK_ENV, "TRADESMART_LIVE_ORDER_UAT_IGNORE_OPEN": "777"}
    session = _session(_prod(), tmp_path, env)
    assert session.mock is True and session.ignored_open == frozenset({"777"})


def test_the_switch_date_is_compared_with_the_ist_date(tmp_path: Path) -> None:
    # 2026-11-13 20:00 UTC is 2026-11-14 01:30 IST: the switch date is today.
    session = _session(_prod(), tmp_path, now=datetime(2026, 11, 13, 20, 0, tzinfo=UTC))
    assert session.mock is True and session.trading_day == SATURDAY


def test_the_session_rechecks_the_switch_against_the_clock(tmp_path: Path) -> None:
    session = _session(_prod(), tmp_path)
    session.today = lambda: SATURDAY
    assert session.mock_refusal() is None
    session.today = lambda: SUNDAY  # the run crossed midnight IST
    reason = session.mock_refusal()
    assert reason is not None and "today" in reason


# -- resume -------------------------------------------------------------------------------------


def test_a_mock_run_resumes_with_the_same_switch_date(tmp_path: Path) -> None:
    first = _session(_prod(), tmp_path)
    gate.release_run_lock(first)
    env = {**MOCK_ENV, "TRADESMART_UAT_RUN_ID": first.run_id}
    later = datetime(2026, 11, 14, 14, 0, tzinfo=IST)
    second = _session(_prod(), tmp_path, env, now=later)
    assert second.resumed is True and second.mock is True and second.run_id == first.run_id


def test_a_uat_run_cannot_be_resumed_in_mock_mode(tmp_path: Path) -> None:
    t = FakeTime()
    first = gate.matrix_session(
        MATRIX_ENV, MatrixClient(), root=tmp_path, now=SAT_MORNING,  # type: ignore[arg-type]
        sleep=t.sleep, clock=t.clock,
    )  # fmt: skip
    gate.release_run_lock(first)
    client = _prod()
    env = {**MOCK_ENV, "TRADESMART_UAT_RUN_ID": first.run_id}
    with pytest.raises(Refusal, match="mock"):
        _session(client, tmp_path, env)
    assert client.calls == []


def test_a_mock_run_cannot_be_resumed_outside_mock_mode(tmp_path: Path) -> None:
    first = _session(_prod(), tmp_path)
    gate.release_run_lock(first)
    client = MatrixClient()  # UAT, the same day
    env = {**MATRIX_ENV, "TRADESMART_UAT_RUN_ID": first.run_id}
    t = FakeTime()
    with pytest.raises(Refusal, match="mock"):
        gate.matrix_session(
            env, client, root=tmp_path, now=SAT_MORNING,  # type: ignore[arg-type]
            sleep=t.sleep, clock=t.clock,
        )  # fmt: skip
    assert client.calls == []


def test_a_mock_run_with_another_switch_date_is_not_resumed(tmp_path: Path) -> None:
    first = _session(_prod(), tmp_path)
    gate.release_run_lock(first)
    run_file = first.run_dir / "run.json"
    data = json.loads(run_file.read_text(encoding="utf-8"))
    data["mock_session"] = "2026-11-07"  # tampered: the run's switch date differs
    run_file.write_text(json.dumps(data), encoding="utf-8")
    client = _prod()
    env = {**MOCK_ENV, "TRADESMART_UAT_RUN_ID": first.run_id}
    with pytest.raises(Refusal, match="mock"):
        _session(client, tmp_path, env)
    assert client.calls == []


# -- the limits preflight -----------------------------------------------------------------------


class _LimitsClient:
    def __init__(self, limits: dict[str, Any]) -> None:
        self.limits = limits
        self.calls = 0

    def margins(self) -> Any:
        from tradesmart.models.portfolio import Limits

        self.calls += 1
        return Limits.model_validate(self.limits)


def test_limits_preflight_takes_the_minimum_and_the_label() -> None:
    value = str(safety.MOCK_MIN_LIMIT)
    client = _LimitsClient({"stat": "Ok", "cash": value, "turnoverlmt": value,
                            "pendordvallmt": value})  # fmt: skip
    mock = safety.limits_preflight(client, safety.MOCK_MIN_LIMIT, "mock-session")  # type: ignore[arg-type]
    assert mock.refusal is None and mock.record()["minimum"] == value
    uat = safety.limits_preflight(client, safety.UAT_MIN_LIMIT, "UAT")  # type: ignore[arg-type]
    assert uat.refusal is not None and uat.refusal.startswith("UAT preflight refused")
    assert uat.record()["minimum"] == str(safety.UAT_MIN_LIMIT)
    assert client.calls == 2


def test_the_mock_preflight_message_names_the_mock_session() -> None:
    client = _LimitsClient({"stat": "Ok", "cash": "1"})
    check = safety.limits_preflight(
        client,  # type: ignore[arg-type]
        safety.MOCK_MIN_LIMIT,
        "mock-session",
        ask=mock_session.LIMITS_ASK,
    )
    assert check.refusal is not None
    assert check.refusal.startswith("mock-session preflight refused before any order")
    assert mock_session.LIMITS_ASK in check.refusal
    assert "UAT" not in check.refusal


# -- the owner's OCO switch (design 2026-11-20 E3) ----------------------------------------------

OCO = "TRADESMART_LIVE_MOCK_OCO"
OCO_ON = {OCO: "oco in mock session 2026-11-14"}


def test_the_oco_switch_is_on_for_the_exact_phrase_of_today() -> None:
    assert mock_session.OCO_ENV == OCO
    assert mock_session.oco_switch_on({**SWITCH, **OCO_ON}, SATURDAY) is True
    assert mock_session.oco_switch_on(OCO_ON, SATURDAY) is True  # the phrase alone decides


@pytest.mark.parametrize(
    "value",
    [
        pytest.param(None, id="missing"),
        pytest.param("", id="blank"),
        pytest.param("oco in mock session 2026-11-13", id="yesterday"),
        pytest.param("oco in mock session 2026-11-15", id="tomorrow"),
        pytest.param(" oco in mock session 2026-11-14", id="leading-space"),
        pytest.param("oco in mock session 2026-11-14 ", id="trailing-space"),
        pytest.param("oco in mock session 2026-11-14\n", id="trailing-newline"),
        pytest.param("oco in  mock session 2026-11-14", id="inner-double-space"),
        pytest.param("OCO in mock session 2026-11-14", id="upper-case"),
        pytest.param("Oco In Mock Session 2026-11-14", id="title-case"),
        pytest.param("oco in mock session 14-11-2026", id="other-date-format"),
        pytest.param("mock session 2026-11-14", id="the-mock-phrase"),
        pytest.param("1", id="one"),
    ],
)
def test_the_oco_switch_is_never_fuzzy_matched(value: str | None) -> None:
    """Review Focus 2: yesterday's date, extra spaces or another letter case are refused."""
    environ = dict(SWITCH)
    if value is not None:
        environ[OCO] = value
    assert mock_session.oco_switch_on(environ, SATURDAY) is False


def test_a_mock_session_with_the_oco_switch_has_mock_oco(tmp_path: Path) -> None:
    session = _session(_prod(), tmp_path, {**MOCK_ENV, **OCO_ON})
    assert session.mock is True and session.mock_oco is True


@pytest.mark.parametrize(
    "extra",
    [
        pytest.param({}, id="missing"),
        pytest.param({OCO: "oco in mock session 2026-11-13"}, id="yesterday"),
        pytest.param({OCO: "oco in mock session 2026-11-14 "}, id="extra-space"),
        pytest.param({OCO: "OCO in mock session 2026-11-14"}, id="wrong-case"),
    ],
)
def test_a_mock_session_without_the_exact_oco_switch_has_no_mock_oco(
    tmp_path: Path, extra: dict[str, str]
) -> None:
    session = _session(_prod(), tmp_path, {**MOCK_ENV, **extra})
    assert session.mock is True and session.mock_oco is False


def test_the_oco_switch_is_compared_with_the_ist_date_of_the_session(tmp_path: Path) -> None:
    # 2026-11-13 20:00 UTC is 2026-11-14 01:30 IST: the OCO switch of 2026-11-14 is today's.
    session = _session(
        _prod(), tmp_path, {**MOCK_ENV, **OCO_ON}, now=datetime(2026, 11, 13, 20, 0, tzinfo=UTC)
    )
    assert session.mock_oco is True


def test_a_uat_session_never_has_mock_oco_even_with_the_oco_switch(tmp_path: Path) -> None:
    t = FakeTime()
    env = {**MATRIX_ENV, OCO: "oco in mock session 2026-11-13"}
    session = gate.matrix_session(
        env, MatrixClient(), root=tmp_path,  # type: ignore[arg-type]
        now=datetime(2026, 11, 13, 10, 0, tzinfo=IST), sleep=t.sleep, clock=t.clock,
    )  # fmt: skip
    assert session.uat is True and session.mock is False and session.mock_oco is False


def test_mock_oco_outside_mock_mode_is_refused(tmp_path: Path) -> None:
    session = _session(_prod(), tmp_path, {**MOCK_ENV, **OCO_ON})
    with pytest.raises(Refusal, match="mock"):
        gate.MatrixSession(
            client=session.client,
            run_id=session.run_id,
            trading_day=session.trading_day,
            run_dir=session.run_dir,
            ledger=session.ledger,
            guard=session.guard,
            uat=True,
            mock_oco=True,
        )


# -- the owner's order-rate switch (design §9 R1, 2026-11-28) -----------------------------------

RATE = "TRADESMART_LIVE_MOCK_ORDER_RATE"
RATE_600 = {RATE: "600 orders per minute in mock session 2026-11-14"}


def test_the_rate_switch_reads_the_exact_phrase_of_today() -> None:
    assert mock_session.RATE_ENV == RATE
    assert mock_session.rate_switch(RATE_600, SATURDAY) == 600
    assert mock_session.rate_switch({RATE: "10 orders per minute in mock session 2026-11-14"},
                                    SATURDAY) == 10  # fmt: skip
    assert mock_session.rate_switch({}, SATURDAY) is None  # unset: no switch


def test_default_order_rate_is_600() -> None:
    """Order rate 600 design §5.3: every run's clients carry 600 by default (the vendor's limit,
    modify and cancel included), in UAT and in a mock session without the switch."""
    assert mock_session.DEFAULT_ORDER_RATE == 600
    assert mock_session.order_rate({}, SATURDAY) == 600
    assert gate.order_rate(MOCK_ENV, today=SATURDAY) == 600
    assert gate.order_rate(MATRIX_ENV, today=SATURDAY) == 600


def test_default_pace_per_second_unchanged() -> None:
    """The default 600 must not make the matrix faster per second: without the owner's switch the
    order pacer stays at 6/s and places at 9/s; 9 order calls a second only behind the switch."""
    from tests.live_orders.uat_matrix import batch, order_pacer

    assert order_pacer.order_calls_per_second(600, switched=False) == 6
    assert order_pacer.order_calls_per_second(10, switched=False) == 6
    assert order_pacer.order_calls_per_second(600, switched=True) == 9
    assert order_pacer.order_calls_per_second(360, switched=True) == 6
    assert batch.place_calls_per_second(600) == batch.PACE_PER_SECOND == 9  # as today
    assert batch.place_calls_per_second(600, switched=True) == 9
    assert batch.place_calls_per_second(360, switched=True) == 6
    assert batch.pace_per_minute(600) == batch.ORDER_CALLS_PER_MINUTE == 540


@pytest.mark.parametrize(
    "value",
    [
        pytest.param("0 orders per minute in mock session 2026-11-14", id="zero"),
        pytest.param("1 orders per minute in mock session 2026-11-14", id="one"),
        pytest.param("9 orders per minute in mock session 2026-11-14", id="nine"),
        pytest.param("601 orders per minute in mock session 2026-11-14", id="601"),
        pytest.param("1000 orders per minute in mock session 2026-11-14", id="1000"),
        pytest.param("600.0 orders per minute in mock session 2026-11-14", id="decimal"),
        pytest.param("0600 orders per minute in mock session 2026-11-14", id="leading-zero"),
        pytest.param("+600 orders per minute in mock session 2026-11-14", id="sign"),
        pytest.param("-5 orders per minute in mock session 2026-11-14", id="negative"),
        pytest.param("600 orders per minute in mock session 2026-11-13", id="yesterday"),
        pytest.param("600 orders per minute in mock session 2026-11-15", id="tomorrow"),
        pytest.param(" 600 orders per minute in mock session 2026-11-14", id="leading-space"),
        pytest.param("600 orders per minute in mock session 2026-11-14 ", id="trailing-space"),
        pytest.param("600 orders per minute in mock session 2026-11-14\n", id="newline"),
        pytest.param("600  orders per minute in mock session 2026-11-14", id="double-space"),
        pytest.param("600 Orders per minute in mock session 2026-11-14", id="letter-case"),
        pytest.param(
            "٦٠٠ orders per minute in mock session 2026-11-14", id="non-ascii-digits"
        ),  # fmt: skip
        pytest.param("600", id="number-alone"),
        pytest.param("", id="blank"),
    ],
)
def test_rate_switch_bounds(value: str) -> None:
    """0, 601, ``600.0``, another day's date or any other text: no rate, and a refusal that
    names the variable (in mock mode too) before any API call."""
    environ = {**MOCK_ENV, RATE: value}
    assert mock_session.rate_switch(environ, SATURDAY) is None
    reason = mock_session.rate_refusal(environ, SATURDAY, mock=True)
    assert reason is not None and RATE in reason and "10 to 600" in reason
    reason = gate.gate_refusal(environ, PRODUCTION_URL, gate.SMOKE, today=SATURDAY)
    assert reason is not None and RATE in reason


@pytest.mark.parametrize(
    ("env", "url"),
    [
        pytest.param({**UAT_ENV, **RATE_600}, UAT_URL, id="uat"),
        pytest.param({**MATRIX_ENV, **RATE_600}, UAT_URL, id="uat-matrix"),
        pytest.param(
            {k: v for k, v in {**MOCK_ENV, **RATE_600}.items() if k not in SWITCH},
            PRODUCTION_URL,
            id="production-without-the-mock-switch",
        ),
    ],
)
def test_rate_switch_refused_outside_mock(tmp_path: Path, env: dict[str, str], url: str) -> None:
    assert mock_session.rate_refusal(env, SATURDAY, mock=False) is not None
    reason = gate.gate_refusal(env, url, gate.SMOKE, today=SATURDAY)
    assert reason is not None and RATE in reason and "mock session" in reason
    client = MatrixClient(base_url=url)
    with pytest.raises(Refusal, match=RATE):
        _session(client, tmp_path, env, now=datetime(2026, 11, 14, 10, 0, tzinfo=IST))
    assert client.calls == [] and list(tmp_path.iterdir()) == []  # before any API call


GTT_ENV = "TRADESMART_LIVE_MOCK_GTT"
AMO_ENV = "TRADESMART_LIVE_MOCK_AMO"
GTT_ON = {GTT_ENV: "gtt in mock session 2026-11-14"}
AMO_ON = {AMO_ENV: "amo in mock session 2026-11-14"}


def _refused_rate_with(tmp_path: Path, extra: dict[str, str], name: str) -> None:
    environ = {**MOCK_ENV, **RATE_600, **extra}
    reason = gate.gate_refusal(environ, PRODUCTION_URL, gate.SMOKE, today=SATURDAY)
    assert reason is not None
    assert RATE in reason and name in reason and "separate mock runs" in reason
    client = MatrixClient(base_url=PRODUCTION_URL)
    client.config = ClientConfig(base_url=PRODUCTION_URL, order_rate_limit_per_minute=600)
    with pytest.raises(Refusal, match=name):
        _session(client, tmp_path, environ)
    assert client.calls == [] and list(tmp_path.iterdir()) == []  # before any API call


@pytest.mark.parametrize("value", [GTT_ON[GTT_ENV], "", "anything"])
def test_rate_switch_never_with_gtt_switch(tmp_path: Path, value: str) -> None:
    """Design §9 R2: any value of the GTT variable counts as set."""
    _refused_rate_with(tmp_path, {GTT_ENV: value}, GTT_ENV)


@pytest.mark.parametrize("value", [AMO_ON[AMO_ENV], "", "anything"])
def test_rate_switch_never_with_amo_switch(tmp_path: Path, value: str) -> None:
    _refused_rate_with(tmp_path, {AMO_ENV: value}, AMO_ENV)


def test_rate_switch_with_the_oco_switch_is_still_allowed() -> None:
    environ = {**MOCK_ENV, **RATE_600, **OCO_ON}
    assert gate.gate_refusal(environ, PRODUCTION_URL, gate.SMOKE, today=SATURDAY) is None


def test_gtt_and_amo_switches_alone_are_still_allowed() -> None:
    for extra in (GTT_ON, AMO_ON, {**GTT_ON, **AMO_ON}):
        environ = {**MOCK_ENV, **extra}
        assert gate.gate_refusal(environ, PRODUCTION_URL, gate.SMOKE, today=SATURDAY) is None


def test_rate_switch_sets_sdk_and_pacing(tmp_path: Path) -> None:
    from tests._environment import environment_config
    from tests.live_orders.uat_matrix import batch

    environ = {**MOCK_ENV, **RATE_600}
    assert gate.collection_refusal(environ, gate.SMOKE, today=SATURDAY) is None
    assert gate.order_rate(environ, today=SATURDAY) == 600
    # the harness client is built with the run's rate (the switch's N, else the default 600)
    config = environment_config(environ, order_rate_limit_per_minute=600)
    assert config.order_rate_limit_per_minute == 600
    session = _session(_rate_client(600), tmp_path, environ)
    assert session.mock is True and session.order_rate == 600 and session.rate_switched
    run = json.loads((session.run_dir / "run.json").read_text(encoding="utf-8"))
    assert run["order_rate_per_minute"] == 600
    assert run["order_calls_per_second"] == 9  # the switch's per-second speed-up, recorded
    assert batch.pace_per_minute(600) == 540
    assert session.order_pacer.per_minute == 540  # every order call, cancels included
    assert batch.run_pacer(session).per_second == batch.PACE_PER_SECOND == 9
    session.today = lambda: SATURDAY
    assert session.mock_refusal() is None  # re-checked before every place and modify
    session.mock_environ = {**session.mock_environ, RATE: "600 orders per minute in mock "
                            "session 2026-11-13"}  # fmt: skip
    reason = session.mock_refusal()
    assert reason is not None and RATE in reason
    assert RATE in mock_session.snapshot(environ)


def test_the_harness_client_must_carry_the_runs_rate(tmp_path: Path) -> None:
    client = _prod()  # built with the run's default 600
    with pytest.raises(Refusal, match="order_rate_limit_per_minute"):
        _session(client, tmp_path, {**MOCK_ENV, **RATE_300})
    assert client.calls == [] and list(tmp_path.iterdir()) == []
    old = _rate_client(200)  # the SDK's old default: refused without the switch too
    with pytest.raises(Refusal, match="order_rate_limit_per_minute"):
        _session(old, tmp_path)
    assert old.calls == [] and list(tmp_path.iterdir()) == []


def test_rate_unset_runs_at_600_and_six_a_second(tmp_path: Path) -> None:
    from tests.live_orders.uat_matrix import batch

    assert gate.order_rate(MOCK_ENV, today=SATURDAY) == 600
    for session in (
        _session(_prod(), tmp_path / "mock"),
        gate.matrix_session(
            MATRIX_ENV,
            MatrixClient(),  # type: ignore[arg-type]
            root=tmp_path / "uat",
            now=datetime(2026, 11, 13, 10, 0, tzinfo=IST),
            sleep=FakeTime().sleep,
            clock=FakeTime().clock,
        ),
    ):
        assert session.order_rate == 600 and not session.rate_switched
        assert session.order_pacer.per_second == 6  # as today: no faster per second
        assert session.order_pacer.per_minute == batch.ORDER_CALLS_PER_MINUTE == 540
        assert batch.run_pacer(session).per_second == batch.PACE_PER_SECOND == 9
        run = json.loads((session.run_dir / "run.json").read_text(encoding="utf-8"))
        assert run["order_rate_per_minute"] == 600
        assert run["order_calls_per_second"] == 6
        assert RATE not in session.mock_environ


def test_a_session_rate_outside_mock_mode_is_refused(tmp_path: Path) -> None:
    session = _session(_prod(), tmp_path)
    with pytest.raises(Refusal, match="mock"):
        gate.MatrixSession(
            client=session.client,
            run_id=session.run_id,
            trading_day=session.trading_day,
            run_dir=session.run_dir,
            ledger=session.ledger,
            guard=session.guard,
            uat=True,
            order_rate=300,
        )


# -- R1 addendum (owner, 2026-11-28): per-second pace, 10-600, resume ---------------------------


@pytest.mark.parametrize(
    ("rate", "orders", "places"),
    [
        pytest.param(10, 6, 6, id="10"),
        pytest.param(200, 6, 6, id="200"),
        pytest.param(360, 6, 6, id="360"),
        pytest.param(361, 7, 7, id="361"),
        pytest.param(420, 7, 7, id="420"),
        pytest.param(421, 8, 8, id="421"),
        pytest.param(480, 8, 8, id="480"),
        pytest.param(481, 9, 9, id="481"),
        pytest.param(540, 9, 9, id="540"),
        pytest.param(600, 9, 9, id="600"),
    ],
)
def test_the_switched_per_second_pace_follows_the_rate(rate: int, orders: int, places: int) -> None:
    """With the owner's switch: ``max(6, ceil(N / 60))``, at most 9, for every order call, and
    the place pacer at the same pace (never above it). Without it both stay 6 and 9 at any N."""
    from tests.live_orders.uat_matrix import batch, order_pacer

    assert order_pacer.order_calls_per_second(rate, switched=True) == orders
    assert batch.place_calls_per_second(rate, switched=True) == places
    assert min(places, orders) == orders  # places go out at the order pacer's pace
    assert order_pacer.order_calls_per_second(rate, switched=False) == 6
    assert batch.place_calls_per_second(rate) == 9


def test_a_600_session_paces_order_calls_at_nine_a_second(tmp_path: Path) -> None:
    from tests.live_orders.uat_matrix import batch
    from tests.live_orders.uat_matrix.run_group import RunGroup

    session = _session(_rate_client(600), tmp_path, {**MOCK_ENV, **RATE_600})
    assert session.order_pacer.per_second == 9
    assert batch.run_pacer(session).per_second == 9
    assert session.client.config.order_rate_limit_per_second == 10  # the SDK default: no algo id
    group = RunGroup(("python",))
    order, _ = group.pacers(session.clock, session.sleep, per_second=9, per_minute=540)
    assert (order.per_second, order.per_minute) == (9, 540)
    plain = _session(_prod(), tmp_path / "plain")
    assert plain.order_pacer.per_second == 6 and batch.run_pacer(plain).per_second == 9


ALGO_SECOND = "ALGO_CHK: More than 10 orders received in the previous second"


def test_an_algo_chk_per_second_refusal_is_an_environment_limit_in_a_switched_run(
    tmp_path: Path,
) -> None:
    from tests.live_orders.uat_matrix import expect

    assert expect.environment_refusal(ALGO_SECOND) is None  # unswitched: as today
    kind = expect.environment_refusal(ALGO_SECOND, per_second=9)
    assert kind == "orders per second, paced at 9/s"
    market = "Rejected : ALGO_CHK: MKT Order type not allowed for API order"
    assert expect.environment_refusal(market, per_second=9) is None  # F27 stays the oracle's
    session = _session(_rate_client(600), tmp_path, {**MOCK_ENV, **RATE_600})
    assert session.environment_refusal(ALGO_SECOND) == "orders per second, paced at 9/s"
    assert _session(_prod(), tmp_path / "plain").environment_refusal(ALGO_SECOND) is None


def _rate_client(rate: int) -> MatrixClient:
    client = MatrixClient(base_url=PRODUCTION_URL)
    client.config = ClientConfig(base_url=PRODUCTION_URL, order_rate_limit_per_minute=rate)
    return client


RATE_300 = {RATE: "300 orders per minute in mock session 2026-11-14"}


@pytest.mark.parametrize(
    ("first", "then", "allowed", "refusal"),
    [
        pytest.param({}, RATE_600, False, "6 order calls a second", id="unset-then-600"),
        pytest.param(RATE_600, {}, False, "9 order calls a second", id="600-then-unset"),
        pytest.param(
            RATE_600,
            {RATE: "590 orders per minute in mock session 2026-11-14"},
            False,
            "order rate",
            id="600-then-590",
        ),  # fmt: skip
        pytest.param({}, RATE_300, False, "order rate", id="unset-then-300"),
        pytest.param(RATE_300, {}, False, "order rate", id="300-then-unset"),
        pytest.param(RATE_600, RATE_600, True, None, id="600-then-600"),
        pytest.param(RATE_300, RATE_300, True, None, id="300-then-300"),
        pytest.param({}, {}, True, None, id="unset-then-unset"),
    ],
)
def test_a_resume_must_carry_the_run_files_rate_and_pace(
    tmp_path: Path,
    first: dict[str, str],
    then: dict[str, str],
    allowed: bool,
    refusal: str | None,
) -> None:
    one = _session(
        _rate_client(mock_session.order_rate(first, SATURDAY)), tmp_path, {**MOCK_ENV, **first}
    )
    gate.release_run_lock(one)
    env = {**MOCK_ENV, **then, "TRADESMART_UAT_RUN_ID": one.run_id}
    again = mock_session.order_rate(env, SATURDAY)
    client = _rate_client(again)
    later = datetime(2026, 11, 14, 14, 0, tzinfo=IST)
    if allowed:
        second = _session(client, tmp_path, env, now=later)
        assert second.resumed is True and second.order_rate == again
        return
    assert refusal is not None
    with pytest.raises(Refusal, match=refusal):
        _session(client, tmp_path, env, now=later)
    assert client.calls == []  # before any API call


def _rewrite_run_file(session: gate.MatrixSession, **changes: object) -> None:
    path = session.run_dir / gate.RUN_FILE_NAME
    data = json.loads(path.read_text(encoding="utf-8"))
    for name, value in changes.items():
        if value is None:
            data.pop(name, None)
        else:
            data[name] = value
    path.write_text(json.dumps(data), encoding="utf-8")


def test_resume_needs_same_pace(tmp_path: Path) -> None:
    """A run recorded at 9 order calls a second resumes only with the switch (and the other way
    round)."""
    later = datetime(2026, 11, 14, 14, 0, tzinfo=IST)
    fast = _session(_rate_client(600), tmp_path / "fast", {**MOCK_ENV, **RATE_600})
    gate.release_run_lock(fast)
    resume_fast = {gate.RUN_ID_ENV: fast.run_id}
    with pytest.raises(Refusal, match="9 order calls a second"):
        _session(_prod(), tmp_path / "fast", {**MOCK_ENV, **resume_fast}, now=later)
    again = _session(
        _rate_client(600), tmp_path / "fast", {**MOCK_ENV, **RATE_600, **resume_fast}, now=later
    )
    assert again.resumed is True and again.order_pacer.per_second == 9
    plain = _session(_prod(), tmp_path / "plain")
    gate.release_run_lock(plain)
    resume_plain = {gate.RUN_ID_ENV: plain.run_id}
    with pytest.raises(Refusal, match="6 order calls a second"):
        _session(
            _rate_client(600), tmp_path / "plain", {**MOCK_ENV, **RATE_600, **resume_plain},
            now=later,
        )  # fmt: skip


def _old_run(tmp_path: Path, environ: Mapping[str, str], **fields: object) -> dict[str, str]:
    """A run written before the pace field (``order_calls_per_second`` removed, the rate field
    as given: ``None`` removes it too); the resume variable for it."""
    rate = mock_session.order_rate(environ, SATURDAY)
    old = _session(_rate_client(rate), tmp_path, {**MOCK_ENV, **environ})
    gate.release_run_lock(old)
    _rewrite_run_file(old, order_calls_per_second=None, **fields)
    return {gate.RUN_ID_ENV: old.run_id}


def test_an_old_unswitched_run_recorded_at_200_is_not_resumed_at_600(tmp_path: Path) -> None:
    """Order rate 600 design §5.3: a run file from before the change without either field was
    an unswitched run at the old default 200: refused under the new default (and at 600)."""
    later = datetime(2026, 11, 14, 14, 0, tzinfo=IST)
    resume = _old_run(tmp_path, {}, order_rate_per_minute=None)
    client = _prod()
    with pytest.raises(Refusal, match="order rate was 200 a minute"):
        _session(client, tmp_path, {**MOCK_ENV, **resume}, now=later)
    assert client.calls == []
    with pytest.raises(Refusal, match="order rate was 200 a minute"):
        _session(_rate_client(600), tmp_path, {**MOCK_ENV, **RATE_600, **resume}, now=later)
    switched_200 = {RATE: "200 orders per minute in mock session 2026-11-14"}
    again = _session(_rate_client(200), tmp_path, {**MOCK_ENV, **switched_200, **resume}, now=later)
    assert again.resumed is True  # only the same rate (200, through the switch) at 6/s


def test_an_old_switched_600_run_without_the_pace_resumes_only_with_the_switch(
    tmp_path: Path,
) -> None:
    """An old switched run (``order_rate_per_minute`` 600, no pace field) was paced by the old
    formula at 9 a second: refused without the switch (6/s), resumed with it."""
    later = datetime(2026, 11, 14, 14, 0, tzinfo=IST)
    resume = _old_run(tmp_path, RATE_600)
    client = _prod()
    with pytest.raises(Refusal, match="9 order calls a second"):
        _session(client, tmp_path, {**MOCK_ENV, **resume}, now=later)
    assert client.calls == []
    again = _session(_rate_client(600), tmp_path, {**MOCK_ENV, **RATE_600, **resume}, now=later)
    assert again.resumed is True and again.order_pacer.per_second == 9
    old_300 = _old_run(tmp_path / "300", RATE_300)  # the old formula: 6/s up to 480
    resumed = _session(_rate_client(300), tmp_path / "300", {**MOCK_ENV, **RATE_300, **old_300},
                       now=later)  # fmt: skip
    assert resumed.resumed is True and resumed.order_pacer.per_second == 6


# -- the owner's GTT and AMO switches (design §9 G1-G4, 2026-11-28) -----------------------------

GTT = "TRADESMART_LIVE_MOCK_GTT"
AMO = "TRADESMART_LIVE_MOCK_AMO"
GTT_ON = {GTT: "gtt in mock session 2026-11-14"}
AMO_ON = {AMO: "amo in mock session 2026-11-14"}


def test_the_gtt_and_amo_switches_are_on_for_the_exact_phrase_of_today() -> None:
    assert mock_session.GTT_ENV == GTT and mock_session.AMO_ENV == AMO
    assert mock_session.gtt_switch_on({**SWITCH, **GTT_ON}, SATURDAY) is True
    assert mock_session.amo_switch_on({**SWITCH, **AMO_ON}, SATURDAY) is True
    assert mock_session.gtt_switch_on(GTT_ON, SATURDAY) is True  # the phrase alone decides
    assert mock_session.amo_switch_on(AMO_ON, SATURDAY) is True


def _fuzzy(word: str) -> list[Any]:
    return [
        pytest.param(None, id="missing"),
        pytest.param("", id="blank"),
        pytest.param(f"{word} in mock session 2026-11-13", id="yesterday"),
        pytest.param(f"{word} in mock session 2026-11-15", id="tomorrow"),
        pytest.param(f" {word} in mock session 2026-11-14", id="leading-space"),
        pytest.param(f"{word} in mock session 2026-11-14 ", id="trailing-space"),
        pytest.param(f"{word} in mock session 2026-11-14\n", id="trailing-newline"),
        pytest.param(f"{word} in  mock session 2026-11-14", id="inner-double-space"),
        pytest.param(f"{word.upper()} in mock session 2026-11-14", id="upper-case"),
        pytest.param(f"{word.title()} In Mock Session 2026-11-14", id="title-case"),
        pytest.param(f"{word} in mock session 14-11-2026", id="other-date-format"),
        pytest.param("mock session 2026-11-14", id="the-mock-phrase"),
        pytest.param("oco in mock session 2026-11-14", id="the-oco-phrase"),
        pytest.param("1", id="one"),
    ]


@pytest.mark.parametrize("value", _fuzzy("gtt"))
def test_the_gtt_switch_is_never_fuzzy_matched(value: str | None) -> None:
    environ = dict(SWITCH)
    if value is not None:
        environ[GTT] = value
    assert mock_session.gtt_switch_on(environ, SATURDAY) is False


@pytest.mark.parametrize("value", _fuzzy("amo"))
def test_the_amo_switch_is_never_fuzzy_matched(value: str | None) -> None:
    environ = dict(SWITCH)
    if value is not None:
        environ[AMO] = value
    assert mock_session.amo_switch_on(environ, SATURDAY) is False


def test_each_switch_opens_only_its_own_family() -> None:
    gtt_phrase_as_amo = {AMO: "gtt in mock session 2026-11-14"}
    amo_phrase_as_gtt = {GTT: "amo in mock session 2026-11-14"}
    assert mock_session.amo_switch_on({**SWITCH, **GTT_ON, **gtt_phrase_as_amo}, SATURDAY) is False
    assert mock_session.gtt_switch_on({**SWITCH, **AMO_ON, **amo_phrase_as_gtt}, SATURDAY) is False
    assert mock_session.oco_switch_on({**SWITCH, **GTT_ON, **AMO_ON}, SATURDAY) is False
    every = {**SWITCH, **OCO_ON}
    assert not mock_session.gtt_switch_on(every, SATURDAY)
    assert not mock_session.amo_switch_on(every, SATURDAY)


def test_the_snapshot_keeps_both_switches_for_the_recheck() -> None:
    snap = mock_session.snapshot({**SWITCH, **GTT_ON, **AMO_ON, "OTHER": "x"})
    assert snap[GTT] == GTT_ON[GTT] and snap[AMO] == AMO_ON[AMO]
    assert "OTHER" not in snap


@pytest.mark.parametrize(
    ("extra", "gtt_on", "amo_on"),
    [
        pytest.param({**GTT_ON}, True, False, id="gtt"),
        pytest.param({**AMO_ON}, False, True, id="amo"),
        pytest.param({**GTT_ON, **AMO_ON}, True, True, id="both"),
        pytest.param({**OCO_ON}, False, False, id="oco-only"),
        pytest.param({GTT: "gtt in mock session 2026-11-13"}, False, False, id="gtt-yesterday"),
        pytest.param({AMO: "AMO in mock session 2026-11-14"}, False, False, id="amo-case"),
    ],
)
def test_a_mock_session_carries_the_gtt_and_amo_switches(
    tmp_path: Path, extra: dict[str, str], gtt_on: bool, amo_on: bool
) -> None:
    session = _session(_prod(), tmp_path, {**MOCK_ENV, **extra})
    assert session.mock is True
    assert session.mock_gtt is gtt_on and session.mock_amo is amo_on
    assert session.mock_oco is (OCO in extra)


def test_a_uat_session_never_has_mock_gtt_or_amo(tmp_path: Path) -> None:
    t = FakeTime()
    env = {**MATRIX_ENV, GTT: "gtt in mock session 2026-11-13",
           AMO: "amo in mock session 2026-11-13"}  # fmt: skip
    session = gate.matrix_session(
        env, MatrixClient(), root=tmp_path,  # type: ignore[arg-type]
        now=datetime(2026, 11, 13, 10, 0, tzinfo=IST), sleep=t.sleep, clock=t.clock,
    )  # fmt: skip
    assert session.uat is True and session.mock_gtt is False and session.mock_amo is False


@pytest.mark.parametrize("flag", ["mock_gtt", "mock_amo"])
def test_mock_gtt_or_amo_outside_mock_mode_is_refused(tmp_path: Path, flag: str) -> None:
    session = _session(_prod(), tmp_path, {**MOCK_ENV, **GTT_ON, **AMO_ON})
    with pytest.raises(Refusal, match="mock"):
        gate.MatrixSession(
            client=session.client,
            run_id=session.run_id,
            trading_day=session.trading_day,
            run_dir=session.run_dir,
            ledger=session.ledger,
            guard=session.guard,
            uat=True,
            **{flag: True},  # type: ignore[arg-type]
        )


@pytest.mark.parametrize("name", [GTT, AMO])
def test_the_switches_are_rechecked_before_every_place_and_modify(
    tmp_path: Path, name: str
) -> None:
    session = _session(_prod(), tmp_path, {**MOCK_ENV, **GTT_ON, **AMO_ON})
    session.today = lambda: SATURDAY
    assert session.mock_refusal() is None
    stale = dict(session.mock_environ)
    stale[name] = stale[name].replace("2026-11-14", "2026-11-13")
    session.mock_environ = stale
    reason = session.mock_refusal()
    assert reason is not None and name in reason


# -- collection: far cases only, each family behind its own switch ------------------------------

GTT_FAR = "gtt-nse-b-cnc-lmt-day-buy"
GTT_FIRES = "gtt-nse-b-cnc-lmt-day-buy-fires"


def test_the_mock_gtt_cases_are_the_far_gtt_only() -> None:
    from tests.live_orders.uat_matrix import cases_gtt

    assert frozenset({GTT_FAR}) == mock_session.MOCK_GTT_CASES
    assert cases_gtt.FAR.id == GTT_FAR and cases_gtt.FIRES.id == GTT_FIRES
    assert set(cases_gtt.FAR_CASES) == set(mock_session.MOCK_GTT_CASES)


def test_the_mock_amo_cases_are_far_limit_day_cases_judged_record() -> None:
    from tests.live_orders.uat_matrix import cases, cases_amo

    by_id = {c.id: c for c in cases_amo.AMO_CASES}
    assert set(by_id) >= mock_session.MOCK_AMO_CASES
    assert {
        "amo-nse-b-mis-lmt-day-buy", "amo-nse-b-mis-lmt-day-sell",
        "amo-nfo-nifty-f-nrml-lmt-day-buy", "amo-nfo-nifty-f-nrml-lmt-day-sell",
        "amo-mcx-crudeoil-f-nrml-lmt-day-buy", "amo-mcx-crudeoil-f-nrml-lmt-day-sell",
        "amo-nse-b-cnc-lmt-day-buy",
    } == mock_session.MOCK_AMO_CASES  # fmt: skip
    for case_id in mock_session.MOCK_AMO_CASES:
        case = by_id[case_id]
        assert (case.prctyp, case.ret, case.outcome) == ("LMT", "DAY", cases.RECORD), case_id
        assert not case.canary and case.segment != "bfo" and case is not cases_amo.INSIDE_PROBE


MOCK_GTT_ENV = {**MOCK_ENV, **GTT_ON}
MOCK_AMO_ENV = {**MOCK_ENV, **AMO_ON}


@pytest.mark.parametrize("value", _fuzzy("gtt"))
@pytest.mark.parametrize("case_id", [GTT_FAR, GTT_FIRES, None])
def test_without_the_exact_gtt_switch_the_gtt_family_skips_at_collection(
    value: str | None, case_id: str | None
) -> None:
    env = dict(MOCK_ENV)
    if value is not None:
        env[GTT] = value
    reason = gate.mock_family_refusal(env, ["m_gtt", "smoke"], case_id=case_id, today=SATURDAY)
    assert reason == mock_session.NO_AMO_GTT


def test_with_the_gtt_switch_the_far_gtt_and_the_reads_are_collected() -> None:
    far = gate.mock_family_refusal(MOCK_GTT_ENV, ["m_gtt"], case_id=GTT_FAR, today=SATURDAY)
    assert far is None
    # gtt_alert_types() / triggered_gtts(): read-only items, no case
    assert gate.mock_family_refusal(MOCK_GTT_ENV, ["m_gtt", "smoke"], today=SATURDAY) is None


@pytest.mark.parametrize("case_id", [GTT_FIRES, "gtt-something-new"])
def test_with_the_gtt_switch_a_gtt_that_could_fire_still_skips_naming_the_rule(
    case_id: str,
) -> None:
    reason = gate.mock_family_refusal(MOCK_GTT_ENV, ["m_gtt"], case_id=case_id, today=SATURDAY)
    assert reason == mock_session.MOCK_GTT_FAR_ONLY
    assert "G2" in reason and "fire" in reason


@pytest.mark.parametrize("value", _fuzzy("amo"))
def test_without_the_exact_amo_switch_the_amo_family_skips_at_collection(
    value: str | None,
) -> None:
    env = dict(MOCK_ENV)
    if value is not None:
        env[AMO] = value
    reason = gate.mock_family_refusal(
        env, ["m_amo"], case_id="amo-nse-b-mis-lmt-day-buy", today=SATURDAY
    )
    assert reason == mock_session.NO_AMO_GTT


def test_with_the_amo_switch_only_the_far_limit_amo_cases_are_collected() -> None:
    from tests.live_orders.uat_matrix import cases_amo

    for case in cases_amo.AMO_CASES:
        reason = gate.mock_family_refusal(MOCK_AMO_ENV, ["m_amo"], case_id=case.id, today=SATURDAY)
        if case.id in mock_session.MOCK_AMO_CASES:
            assert reason is None, case.id
        else:
            assert reason == mock_session.MOCK_AMO_FAR_ONLY, case.id
    no_case = gate.mock_family_refusal(MOCK_AMO_ENV, ["m_amo"], today=SATURDAY)
    assert no_case == mock_session.MOCK_AMO_FAR_ONLY  # an item without a case fails closed
    assert "G2" in mock_session.MOCK_AMO_FAR_ONLY


def test_the_switches_never_open_each_other_or_oco_at_collection() -> None:
    amo_id = "amo-nse-b-mis-lmt-day-buy"
    gtt_only = gate.mock_family_refusal(MOCK_GTT_ENV, ["m_amo"], case_id=amo_id, today=SATURDAY)
    amo_only = gate.mock_family_refusal(MOCK_AMO_ENV, ["m_gtt"], case_id=GTT_FAR, today=SATURDAY)
    assert gtt_only == amo_only == mock_session.NO_AMO_GTT
    both = {**MOCK_ENV, **GTT_ON, **AMO_ON}
    oco = gate.mock_family_refusal(both, ["m_oco"], case_id="oco-far-buy", today=SATURDAY)
    assert oco == mock_session.NO_OCO


def test_the_gtt_and_amo_switches_are_compared_with_today_at_collection() -> None:
    both = {**MOCK_ENV, **GTT_ON, **AMO_ON}
    gtt = gate.mock_family_refusal(both, ["m_gtt"], case_id=GTT_FAR, today=SUNDAY)
    amo_id = "amo-nse-b-mis-lmt-day-buy"
    amo = gate.mock_family_refusal(both, ["m_amo"], case_id=amo_id, today=SUNDAY)
    assert gtt == amo == mock_session.NO_AMO_GTT


def test_compose_passes_the_gtt_and_amo_switches_through() -> None:
    """Bare ``- NAME`` (passed only when set on the host), next to the OCO switch; without them a
    mock run skips the GTT and AMO families (fails closed)."""
    compose = Path(__file__).resolve().parents[2] / "compose.yaml"
    lines = [line.strip() for line in compose.read_text(encoding="utf-8").splitlines()]
    for name in (GTT, AMO):
        assert f"- {name}" in lines, name
        assert not any(line.startswith(f"- {name}=") for line in lines)
    oco = lines.index(f"- {OCO}")
    near = set(range(oco - 3, oco + 4))
    assert {lines.index(f"- {GTT}"), lines.index(f"- {AMO}")} <= near
