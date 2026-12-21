"""``selected_sdks``: which SDKs the matrix runs, from ``TRADESMART_LIVE_SDKS``; and the driver
factories: the stored build they use (``driver_store``), their refusals and the exact command (no
process is started)."""

from __future__ import annotations

import os
import re
import zipfile
from collections.abc import Callable
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from tests.live_orders import mock_session, safety
from tests.live_orders.uat_matrix import driver_store, sdk_select
from tests.live_orders.uat_matrix.driver_process import default_reply_timeout
from tests.live_orders.uat_matrix.sdk_under_test import referee_secrets
from tradesmart import ClientConfig

DRIVERS = ["javascript", "java", "dotnet", "go", "rust"]


@pytest.fixture
def two(monkeypatch: pytest.MonkeyPatch) -> None:
    """A two-entry registry of stand-ins (the real one is checked above)."""
    monkeypatch.setattr(
        sdk_select, "REGISTRY", {"python": lambda *a: "py", "javascript": lambda *a: "js"}
    )


def test_unset_or_blank_is_python_only() -> None:
    assert sdk_select.selected_sdks({}) == ["python"]
    assert sdk_select.selected_sdks({"TRADESMART_LIVE_SDKS": ""}) == ["python"]
    assert sdk_select.selected_sdks({"TRADESMART_LIVE_SDKS": "  "}) == ["python"]


def test_the_variable_name() -> None:
    assert sdk_select.SDKS_ENV == "TRADESMART_LIVE_SDKS"


def test_all_is_every_registered_sdk_in_fixed_order(two: None) -> None:
    assert sdk_select.selected_sdks({"TRADESMART_LIVE_SDKS": "all"}) == ["python", "javascript"]
    assert sdk_select.selected_sdks({"TRADESMART_LIVE_SDKS": " ALL "}) == ["python", "javascript"]


def test_a_comma_list_keeps_order_and_drops_duplicates(two: None) -> None:
    env = {"TRADESMART_LIVE_SDKS": "javascript, python,javascript"}
    assert sdk_select.selected_sdks(env) == ["javascript", "python"]
    assert sdk_select.selected_sdks({"TRADESMART_LIVE_SDKS": "python"}) == ["python"]


def test_an_unknown_name_is_refused_naming_the_known_ones(two: None) -> None:
    with pytest.raises(safety.Refusal) as caught:
        sdk_select.selected_sdks({"TRADESMART_LIVE_SDKS": "python,ruby"})
    assert "ruby" in caught.value.reason
    assert "python" in caught.value.reason and "javascript" in caught.value.reason


def test_javascript_is_known_and_an_unregistered_name_is_refused() -> None:
    assert sdk_select.selected_sdks({"TRADESMART_LIVE_SDKS": "javascript"}) == ["javascript"]
    with pytest.raises(safety.Refusal) as caught:
        sdk_select.selected_sdks({"TRADESMART_LIVE_SDKS": "ruby"})
    assert "python" in caught.value.reason and "javascript" in caught.value.reason


def test_all_with_the_real_registry_is_python_javascript_java_dotnet_go_rust() -> None:
    assert sdk_select.selected_sdks({"TRADESMART_LIVE_SDKS": "all"}) == [
        "python",
        "javascript",
        "java",
        "dotnet",
        "go",
        "rust",
    ]
    assert list(sdk_select.REGISTRY) == ["python", "javascript", "java", "dotnet", "go", "rust"]


def test_java_is_known_alone_and_in_a_list() -> None:
    assert sdk_select.JAVA_NAME == "java"
    assert sdk_select.selected_sdks({"TRADESMART_LIVE_SDKS": "java"}) == ["java"]
    assert sdk_select.selected_sdks({"TRADESMART_LIVE_SDKS": "java,python"}) == ["java", "python"]
    assert sdk_select.selected_sdks({}) == ["python"]  # unset is still Python alone
    with pytest.raises(safety.Refusal) as caught:
        sdk_select.selected_sdks({"TRADESMART_LIVE_SDKS": "Java"})  # names are exact
    assert "known: python, javascript, java, dotnet, go, rust " in caught.value.reason


def test_dotnet_is_known_alone_and_in_a_list() -> None:
    assert sdk_select.DOTNET_NAME == "dotnet"
    assert sdk_select.selected_sdks({"TRADESMART_LIVE_SDKS": "dotnet"}) == ["dotnet"]
    assert sdk_select.selected_sdks({"TRADESMART_LIVE_SDKS": "dotnet,java,python"}) == [
        "dotnet",
        "java",
        "python",
    ]
    assert sdk_select.selected_sdks({}) == ["python"]  # unset is still Python alone
    for spelled in ("DotNet", ".net", "csharp"):  # names are exact
        with pytest.raises(safety.Refusal) as caught:
            sdk_select.selected_sdks({"TRADESMART_LIVE_SDKS": spelled})
        assert "known: python, javascript, java, dotnet, go, rust (or 'all')" in caught.value.reason


def test_go_is_known_alone_and_in_a_list() -> None:
    assert sdk_select.GO_NAME == "go"
    assert sdk_select.selected_sdks({"TRADESMART_LIVE_SDKS": "go"}) == ["go"]
    assert sdk_select.selected_sdks({"TRADESMART_LIVE_SDKS": "go,dotnet,python"}) == [
        "go",
        "dotnet",
        "python",
    ]
    assert sdk_select.selected_sdks({}) == ["python"]  # unset is still Python alone
    assert sdk_select.selected_sdks({"TRADESMART_LIVE_SDKS": " "}) == ["python"]
    for spelled in ("Go", "golang", "GO"):  # names are exact
        with pytest.raises(safety.Refusal) as caught:
            sdk_select.selected_sdks({"TRADESMART_LIVE_SDKS": spelled})
        assert "known: python, javascript, java, dotnet, go, rust (or 'all')" in caught.value.reason


def test_an_empty_item_in_a_list_is_refused(two: None) -> None:
    with pytest.raises(safety.Refusal):
        sdk_select.selected_sdks({"TRADESMART_LIVE_SDKS": "python,,javascript"})


def test_build_makes_the_python_sdk_from_the_client() -> None:
    class Client:
        client_id = "X"

    built: Any = sdk_select.build_sdk("python", Client(), {})  # type: ignore[arg-type]
    assert built.name == "python" and built.client_id == "X"


# -- the driver factories (no process is started here) --------------------------------------------

DRIVER_CLASS = "in.tradesmartonline.sdk.liveorders.Driver"
SERVICE = "META-INF/services/java.net.spi.InetAddressResolverProvider"
# Unified logging and the VM's own console output (a fatal-error banner, a thread dump) on stderr.
JVM_LOG_FLAGS = ["-Xlog:disable", "-Xlog:all=warning:stderr", "-XX:+DisplayVMOutputToStderr"]
FACTORIES = {
    "javascript": sdk_select.build_javascript,
    "java": sdk_select.build_java,
    "dotnet": sdk_select.build_dotnet,
    "go": sdk_select.build_go,
    "rust": sdk_select.build_rust,
}


class Recorded:
    """Stands in for ``DriverSdk``: records how the factory built it (no process starts)."""

    made: list[Recorded] = []

    def __init__(self, command: Any, **kwargs: Any) -> None:
        self.command = list(command)
        self.kwargs = kwargs
        Recorded.made.append(self)


@pytest.fixture
def recorded(monkeypatch: pytest.MonkeyPatch) -> type[Recorded]:
    Recorded.made = []
    monkeypatch.setattr(sdk_select, "DriverSdk", Recorded)
    return Recorded


class Referee:
    """A referee client as the factory sees it: id, config and the saved login's secrets."""

    client_id = "TEST01"

    def __init__(self, config: ClientConfig | None = None) -> None:
        self.config = config if config is not None else ClientConfig()
        token = SimpleNamespace(
            access_token="synthetic-access-token-0001",
            susertoken="synthetic-session-token-0002",
            refresh_token="synthetic-refresh-token-0003",
        )
        self._creds = SimpleNamespace(
            _token=token, _app_key="synthetic-app-key-0004", _secret_key="synthetic-secret-0005"
        )


def _jar(path: Path, *extra: str) -> None:
    """A small real jar (a zip with a manifest, plus the ``extra`` entries)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(path, "w") as jar:
        jar.writestr("META-INF/MANIFEST.MF", "Manifest-Version: 1.0\n")
        for name in extra:
            jar.writestr(name, "x\n")


class Store:
    """A repository of small SDK folders and its driver store (``driver_store`` pointed at them)."""

    def __init__(self, base: Path) -> None:
        self.base = base

    def source(self, name: str) -> Path:
        return self.base / driver_store.SPECS[name].folder / "a-source-file"

    def build(self, name: str, change: Callable[[Path], None] | None = None) -> Path:
        """Store a build of the SDK (``change`` edits it before it is stored): its ``files``."""
        self.source(name).parent.mkdir(exist_ok=True)
        self.source(name).write_text("one\n", encoding="utf-8")
        files = driver_store.begin(name, force=True)
        assert files is not None
        for needed in driver_store.SPECS[name].needed:
            (files / needed).parent.mkdir(parents=True, exist_ok=True)
            (files / needed).write_bytes(b"x")
            (files / needed).chmod(0o755)
        if name == "java":
            _jar(files / "lib" / "slf4j-api-2.0.0.jar")
            _jar(files / "lib" / "jspecify-1.0.0.jar")
        if change is not None:
            change(files)
        return driver_store.finish(name) / driver_store.FILES


@pytest.fixture
def stored(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Store:
    monkeypatch.setattr(driver_store, "REPO", tmp_path / "repo")
    monkeypatch.setattr(driver_store, "STORE_ROOT", tmp_path / "repo" / ".live-drivers")
    (tmp_path / "repo").mkdir()
    return Store(tmp_path / "repo")


def _build(
    name: str, results: Path, environ: dict[str, str] | None = None, referee: Referee | None = None
) -> None:
    FACTORIES[name](
        referee if referee is not None else Referee(),  # type: ignore[arg-type]
        environ if environ is not None else {},
        results_root=results,
    )


def _refused(
    name: str, tmp_path: Path, recorded: type[Recorded], environ: dict[str, str] | None = None
) -> str:
    with pytest.raises(safety.Refusal) as caught:
        _build(name, tmp_path, environ)
    assert recorded.made == []  # no driver, no process
    assert caught.value.reason.endswith("refusing")
    return caught.value.reason


def _command(name: str, files: Path, results: Path) -> list[str]:
    """The exact command of each driver, every path inside the stored build."""
    if name == "javascript":
        return ["node", str(files / "tests" / "live_orders" / "driver.ts")]
    if name == "dotnet":
        return ["dotnet", str(files / "driver" / "TradeSmart.LiveDriver.dll")]
    if name == "java":
        # JVM log lines go to stderr (stdout is the protocol); a crash report goes to the results
        # folder (local only), never the working directory.
        classpath = [
            files / "classes",
            files / "driver-classes",
            files / "lib" / "jspecify-1.0.0.jar",
            files / "lib" / "slf4j-api-2.0.0.jar",
        ]
        return [
            "java",
            *JVM_LOG_FLAGS,
            f"-XX:ErrorFile={results / 'driver-stderr' / 'hs_err_%p.log'}",
            "-cp",
            os.pathsep.join(str(entry) for entry in classpath),
            DRIVER_CLASS,
        ]
    return [str(files / "livedriver")]


def test_every_registered_driver_has_a_store_entry_and_a_factory() -> None:
    assert list(sdk_select.REGISTRY)[1:] == list(driver_store.SPECS) == DRIVERS
    assert [sdk_select.REGISTRY[name] for name in DRIVERS] == [FACTORIES[name] for name in DRIVERS]


@pytest.mark.parametrize("name", DRIVERS)
def test_a_factory_starts_the_stored_driver(
    stored: Store, recorded: type[Recorded], tmp_path: Path, name: str
) -> None:
    files = stored.build(name)
    environ = {"TRADESMART_ENV": "uat"}
    results = tmp_path / "results"
    _build(name, results, environ)
    (built,) = recorded.made
    assert built.command == _command(name, files, results)
    kwargs = built.kwargs
    assert kwargs["environ"] is environ
    assert kwargs["name"] == name
    assert kwargs["referee_client_id"] == "TEST01"
    assert kwargs["secrets"] == referee_secrets(Referee())
    assert kwargs["reply_timeout"] == default_reply_timeout(ClientConfig())
    assert kwargs["order_rate"] is None
    log = kwargs["stderr_log"]
    assert results in log.parents and name in log.name and log.suffix == ".jsonl"
    if name == "java":  # made before the JVM starts, or the report would fall back
        assert (results / "driver-stderr").is_dir()


@pytest.mark.parametrize("name", DRIVERS)
def test_the_registered_factory_uses_the_gates_results_root(
    stored: Store,
    recorded: type[Recorded],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    name: str,
) -> None:
    files = stored.build(name)
    monkeypatch.setattr(sdk_select, "RESULTS_ROOT", tmp_path / "results")
    sdk_select.build_sdk(name, Referee(), {})  # type: ignore[arg-type]
    (built,) = recorded.made
    assert built.command == _command(name, files, tmp_path / "results")
    assert tmp_path / "results" in built.kwargs["stderr_log"].parents


@pytest.mark.parametrize("name", DRIVERS)
def test_a_factory_gives_a_fresh_random_nonce_never_on_the_command_line(
    stored: Store,
    recorded: type[Recorded],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    name: str,
) -> None:
    stored.build(name)
    _build(name, tmp_path)
    _build(name, tmp_path)
    first, second = (item.kwargs["nonce"] for item in recorded.made)
    assert re.fullmatch(r"[0-9a-f]{32}", first) and first != second
    assert first not in repr(recorded.made[0].command)
    monkeypatch.setattr(sdk_select.secrets, "token_hex", lambda n=32: "cd" * 16)
    _build(name, tmp_path)
    assert recorded.made[-1].kwargs["nonce"] == "cd" * 16


@pytest.mark.parametrize("name", DRIVERS)
def test_a_factory_passes_the_switch_rate_to_the_driver(
    stored: Store, recorded: type[Recorded], tmp_path: Path, name: str
) -> None:
    """Mock-session design §9 R1: with the owner's rate switch on, the driver's client uses the
    harness client's rate (``TRADESMART_LIVE_DRIVER_ORDER_RATE``); without it, nothing."""
    stored.build(name)
    switch = {"TRADESMART_ENV": "uat", mock_session.RATE_ENV: "600 orders per minute in mock "
              "session 2026-11-14"}  # fmt: skip
    _build(name, tmp_path, switch, Referee(ClientConfig(order_rate_limit_per_minute=600)))
    _build(name, tmp_path, {"TRADESMART_ENV": "uat"})
    on, off = recorded.made
    assert on.kwargs["order_rate"] == 600
    assert off.kwargs["order_rate"] is None
    assert on.kwargs["reply_timeout"] == default_reply_timeout(ClientConfig())  # max-wait cap


# -- a stored build that cannot be used -----------------------------------------------------------


@pytest.mark.parametrize("name", DRIVERS)
def test_no_stored_build_is_refused_before_any_process(
    stored: Store, recorded: type[Recorded], tmp_path: Path, name: str
) -> None:
    stored.source(name).parent.mkdir()
    reason = _refused(name, tmp_path, recorded)
    assert "is not built" in reason and f"build-drivers.ps1 -Sdk {name}" in reason


@pytest.mark.parametrize("name", DRIVERS)
def test_a_changed_source_is_refused_and_its_return_is_not(
    stored: Store, recorded: type[Recorded], tmp_path: Path, name: str
) -> None:
    stored.build(name)
    stored.source(name).write_text("two\n", encoding="utf-8")
    reason = _refused(name, tmp_path, recorded)
    assert "not built from this source" in reason and "a-source-file" in reason
    assert f"build-drivers.ps1 -Sdk {name}" in reason
    stored.source(name).write_text("one\n", encoding="utf-8")
    _build(name, tmp_path)
    assert len(recorded.made) == 1


@pytest.mark.parametrize("name", DRIVERS)
def test_a_stored_file_changed_since_the_build_is_refused(
    stored: Store, recorded: type[Recorded], tmp_path: Path, name: str
) -> None:
    files = stored.build(name)
    (files / driver_store.SPECS[name].needed[0]).write_bytes(b"other")
    assert "not as it was built" in _refused(name, tmp_path, recorded)


@pytest.mark.parametrize("name", ["go", "rust"])
@pytest.mark.skipif(os.name == "nt", reason="no POSIX execute bit on Windows")
def test_a_binary_that_is_not_executable_is_refused(
    stored: Store, recorded: type[Recorded], tmp_path: Path, name: str
) -> None:
    (stored.build(name) / "livedriver").chmod(0o644)
    assert "livedriver is not executable" in _refused(name, tmp_path, recorded)


@pytest.mark.parametrize(
    ("name", "constant"),
    [
        ("javascript", "JS_DRIVER"),
        ("dotnet", "DOTNET_DRIVER_DLL"),
        ("go", "GO_DRIVER_BINARY"),
        ("rust", "RUST_DRIVER_BINARY"),
    ],
)
def test_a_program_the_build_does_not_hold_is_refused(
    stored: Store,
    recorded: type[Recorded],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    name: str,
    constant: str,
) -> None:
    stored.build(name)
    monkeypatch.setattr(sdk_select, constant, Path("elsewhere"))
    assert "it has no elsewhere" in _refused(name, tmp_path, recorded)


def test_a_java_build_without_the_driver_class_is_refused(
    stored: Store, recorded: type[Recorded], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    stored.build("java")
    monkeypatch.setattr(sdk_select, "JAVA_DRIVER_CLASS", "in.tradesmartonline.sdk.Other")
    assert "it has no in.tradesmartonline.sdk.Other" in _refused("java", tmp_path, recorded)


@pytest.mark.parametrize("folder", ["classes", "driver-classes"])
def test_the_test_only_resolver_service_in_a_java_class_folder_is_refused(
    stored: Store, recorded: type[Recorded], tmp_path: Path, folder: str
) -> None:
    def plant(files: Path) -> None:
        (files / folder / SERVICE).parent.mkdir(parents=True)
        (files / folder / SERVICE).write_text("x\n", encoding="utf-8")

    stored.build("java", plant)
    reason = _refused("java", tmp_path, recorded)
    assert f"its {folder} folder holds {SERVICE}" in reason and "network guard" in reason


def test_a_java_jar_holding_the_resolver_service_is_refused(
    stored: Store, recorded: type[Recorded], tmp_path: Path
) -> None:
    stored.build("java", lambda files: _jar(files / "lib" / "zz-tests.jar", SERVICE))
    assert f"its zz-tests.jar holds {SERVICE}" in _refused("java", tmp_path, recorded)


def test_a_java_jar_that_cannot_be_read_as_a_jar_is_refused(
    stored: Store, recorded: type[Recorded], tmp_path: Path
) -> None:
    def break_one(files: Path) -> None:
        (files / "lib" / "slf4j-api-2.0.0.jar").write_bytes(b"not a zip")

    stored.build("java", break_one)
    reason = _refused("java", tmp_path, recorded)
    assert "slf4j-api-2.0.0.jar cannot be read as a jar (BadZipFile)" in reason


def test_a_java_build_without_dependency_jars_is_refused(
    stored: Store, recorded: type[Recorded], tmp_path: Path
) -> None:
    def empty(files: Path) -> None:
        for path in (files / "lib").iterdir():
            path.unlink()

    stored.build("java", empty)
    assert "holds no dependency jar" in _refused("java", tmp_path, recorded)


@pytest.mark.parametrize("name", DRIVERS)
def test_a_stored_build_that_cannot_be_examined_is_refused(
    stored: Store,
    recorded: type[Recorded],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    name: str,
) -> None:
    stored.build(name)

    def broken(*args: Any) -> Any:
        raise PermissionError("denied")

    monkeypatch.setattr(sdk_select, "_program_problem", broken)
    assert "cannot be examined (PermissionError)" in _refused(name, tmp_path, recorded)


# -- variables that could reach the driver's stdout -----------------------------------------------


@pytest.mark.parametrize("name", ["_JAVA_OPTIONS", "JAVA_TOOL_OPTIONS", "JDK_JAVA_OPTIONS"])
@pytest.mark.parametrize("value", ["-Xlog:all=warning:stdout", "-XX:+PrintFlagsFinal", ""])
def test_a_jvm_options_variable_is_refused_for_the_java_driver_only(
    stored: Store, recorded: type[Recorded], tmp_path: Path, name: str, value: str
) -> None:
    for sdk in DRIVERS:
        stored.build(sdk)
    environ = {"TRADESMART_ENV": "uat", name: value}
    reason = _refused("java", tmp_path, recorded, environ)
    assert f"{name} is set" in reason and "stdout" in reason
    for sdk in DRIVERS:
        if sdk != "java":
            _build(sdk, tmp_path, environ)
    assert len(recorded.made) == len(DRIVERS) - 1


DOTNET_REFUSED_NAMES = (
    "DOTNET_STARTUP_HOOKS",
    "CORECLR_ENABLE_PROFILING",
    "CORECLR_PROFILER",
    "CORECLR_PROFILER_PATH",
    "DOTNET_ADDITIONAL_DEPS",
    "COREHOST_TRACEFILE",
)


def test_the_dotnet_option_variables_are_the_names_and_every_coreclr_variable() -> None:
    assert set(sdk_select.DOTNET_OPTION_VARIABLES) == set(DOTNET_REFUSED_NAMES)
    # Every CORECLR_* name: the profilers (also the platform-suffixed paths), the .NET 7+
    # notification profilers, and whatever a later runtime adds; the driver needs none of them.
    assert sdk_select.DOTNET_OPTION_PREFIXES == ("CORECLR_",)


@pytest.mark.parametrize(
    "name",
    [
        *DOTNET_REFUSED_NAMES,
        "CORECLR_PROFILER_PATH_64",
        "CORECLR_PROFILER_PATH_32",
        "CORECLR_PROFILER_PATH_ARM64",
        "CORECLR_ENABLE_NOTIFICATION_PROFILERS",
        "CORECLR_NOTIFICATION_PROFILERS",
        "CORECLR_NOTIFICATION_PROFILERS_64",
        "CORECLR_PROFILE",
    ],
)
@pytest.mark.parametrize("value", ["/opt/injected/libprofiler.so", "1", ""])
def test_build_dotnet_refuses_a_code_loading_host_variable_in_the_drivers_environment(
    stored: Store, recorded: type[Recorded], tmp_path: Path, name: str, value: str
) -> None:
    stored.build("dotnet")
    with pytest.raises(safety.Refusal) as caught:
        _build("dotnet", tmp_path, {"TRADESMART_ENV": "uat", name: value})
    assert recorded.made == []  # no driver, no process
    reason = caught.value.reason
    assert f"{name} is set" in reason
    assert "stdout" in reason and "unset it in the shell" in reason and "refusing" in reason
    assert value not in reason or value in {"", "1"}  # the value is never echoed


@pytest.mark.parametrize(
    "name", ["DOTNET_ROOT", "DOTNET_CLI_TELEMETRY_OPTOUT", "CORECLR", "MY_CORECLR_PROFILER"]
)
def test_other_dotnet_variables_do_not_refuse(
    stored: Store, recorded: type[Recorded], tmp_path: Path, name: str
) -> None:
    stored.build("dotnet")
    _build("dotnet", tmp_path, {"TRADESMART_ENV": "uat", name: "1"})
    assert len(recorded.made) == 1


@pytest.mark.parametrize("value", ["/hooks/StartupHook.dll", "StartupHook", ""])
def test_build_dotnet_refuses_dotnet_startup_hooks_in_the_drivers_environment(
    stored: Store, recorded: type[Recorded], tmp_path: Path, value: str
) -> None:
    """Ruling R-P2-14, the counterpart of the Java driver's JVM options refusal."""
    stored.build("dotnet")
    with pytest.raises(safety.Refusal) as caught:
        _build("dotnet", tmp_path, {"TRADESMART_ENV": "uat", "DOTNET_STARTUP_HOOKS": value})
    assert recorded.made == []  # no driver, no process
    reason = caught.value.reason
    assert "DOTNET_STARTUP_HOOKS is set" in reason
    assert "stdout" in reason and "unset it in the shell" in reason and "refusing" in reason
    assert value not in reason or not value  # the value is never echoed


def test_the_startup_hooks_check_comes_before_the_build_check(
    stored: Store, recorded: type[Recorded], tmp_path: Path
) -> None:
    with pytest.raises(safety.Refusal) as caught:
        _build("dotnet", tmp_path, {"DOTNET_STARTUP_HOOKS": "Hook"})
    assert "DOTNET_STARTUP_HOOKS" in caught.value.reason  # as build_java checks its variables first
