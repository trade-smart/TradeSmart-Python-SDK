"""``selected_sdks``: which SDKs the matrix runs, from ``TRADESMART_LIVE_SDKS``; ``build_java``:
the Java driver's factory (stale-build refusal and the exact command; no process is started)."""

from __future__ import annotations

import os
import re
import zipfile
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from tests.live_orders import mock_session, safety
from tests.live_orders.uat_matrix import sdk_select
from tests.live_orders.uat_matrix.driver_process import default_reply_timeout
from tests.live_orders.uat_matrix.sdk_under_test import referee_secrets
from tradesmart import ClientConfig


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


def test_all_with_the_real_registry_is_python_then_javascript_then_java() -> None:
    assert sdk_select.selected_sdks({"TRADESMART_LIVE_SDKS": "all"}) == [
        "python",
        "javascript",
        "java",
    ]
    assert list(sdk_select.REGISTRY) == ["python", "javascript", "java"]


def test_java_is_known_alone_and_in_a_list() -> None:
    assert sdk_select.JAVA_NAME == "java"
    assert sdk_select.selected_sdks({"TRADESMART_LIVE_SDKS": "java"}) == ["java"]
    assert sdk_select.selected_sdks({"TRADESMART_LIVE_SDKS": "java,python"}) == ["java", "python"]
    assert sdk_select.selected_sdks({}) == ["python"]  # unset is still Python alone
    with pytest.raises(safety.Refusal) as caught:
        sdk_select.selected_sdks({"TRADESMART_LIVE_SDKS": "Java"})  # names are exact
    assert "known: python, javascript, java " in caught.value.reason


def test_an_empty_item_in_a_list_is_refused(two: None) -> None:
    with pytest.raises(safety.Refusal):
        sdk_select.selected_sdks({"TRADESMART_LIVE_SDKS": "python,,javascript"})


def test_build_makes_the_python_sdk_from_the_client() -> None:
    class Client:
        client_id = "X"

    built: Any = sdk_select.build_sdk("python", Client(), {})  # type: ignore[arg-type]
    assert built.name == "python" and built.client_id == "X"


# -- build_java: the Java driver's factory (no process is started here) -------------------------

DRIVER_CLASS = "in.tradesmartonline.sdk.liveorders.Driver"
DRIVER_CLASS_FILE = "target/driver-classes/" + DRIVER_CLASS.replace(".", "/") + ".class"
SERVICE = "META-INF/services/java.net.spi.InetAddressResolverProvider"
# Unified logging and the VM's own console output (a fatal-error banner, a thread dump) on stderr.
JVM_LOG_FLAGS = ["-Xlog:disable", "-Xlog:all=warning:stderr", "-XX:+DisplayVMOutputToStderr"]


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

    def __init__(self) -> None:
        self.config = ClientConfig()
        token = SimpleNamespace(
            access_token="synthetic-access-token-0001",
            susertoken="synthetic-session-token-0002",
            refresh_token="synthetic-refresh-token-0003",
        )
        self._creds = SimpleNamespace(
            _token=token, _app_key="synthetic-app-key-0004", _secret_key="synthetic-secret-0005"
        )


def _set_mtime(path: Path, seconds: int) -> None:
    os.utime(path, ns=(seconds * 1_000_000_000, seconds * 1_000_000_000))


def _jar(path: Path, *extra: str) -> None:
    """A small real jar (a zip with a manifest, plus the ``extra`` entries)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(path, "w") as jar:
        jar.writestr("META-INF/MANIFEST.MF", "Manifest-Version: 1.0\n")
        for name in extra:
            jar.writestr(name, "x\n")


def _deps(tmp_path: Path) -> list[str]:
    """Two dependency jars in a stand-in Maven cache (absolute paths of existing files)."""
    paths = [
        tmp_path / "m2" / "repository" / "org" / "slf4j" / "slf4j-api-2.0.0.jar",
        tmp_path / "m2" / "repository" / "org" / "jspecify" / "jspecify-1.0.0.jar",
    ]
    for path in paths:
        if not path.exists():
            _jar(path)
    return [str(path) for path in paths]


def _fresh_java(tmp_path: Path) -> Path:
    """A Java tree whose driver build (class + classpath file) is newer than its sources and
    pom.xml, with the SDK's classes folder and no test resources on the driver's classpath."""
    root = tmp_path / "sdk-java"
    main = root / "src" / "main" / "java" / "A.java"
    test = root / "src" / "test" / "java" / "B.java"
    for source in (main, test):
        source.parent.mkdir(parents=True)
        source.write_text("class X {}\n", encoding="utf-8")
        _set_mtime(source, 1_000)
    (root / "pom.xml").write_text("<project/>\n", encoding="utf-8")
    _set_mtime(root / "pom.xml", 1_000)
    (root / "target" / "classes").mkdir(parents=True)
    built = root / DRIVER_CLASS_FILE
    built.parent.mkdir(parents=True)
    built.write_bytes(b"\xca\xfe\xba\xbe")
    _set_mtime(built, 2_000)
    classpath = root / "target" / "driver.classpath"
    # Maven writes the separator of the machine that builds (`;` on Windows); the harness reads
    # it on that same machine.
    classpath.write_text(os.pathsep.join(_deps(tmp_path)), encoding="utf-8")
    _set_mtime(classpath, 2_000)
    return root


def _build(root: Path, results: Path, environ: dict[str, str] | None = None) -> None:
    sdk_select.build_java(
        Referee(),  # type: ignore[arg-type]
        environ if environ is not None else {},
        java_root=root,
        results_root=results,
    )


def _refused(root: Path, tmp_path: Path, recorded: type[Recorded]) -> str:
    with pytest.raises(safety.Refusal) as caught:
        _build(root, tmp_path)
    assert recorded.made == []  # no driver, no process
    return caught.value.reason


def test_build_java_starts_the_driver_class_on_the_built_classpath(
    recorded: type[Recorded], tmp_path: Path
) -> None:
    root = _fresh_java(tmp_path)
    environ = {"TRADESMART_ENV": "uat"}
    _build(root, tmp_path / "results", environ)
    (built,) = recorded.made
    classpath = os.pathsep.join(
        [
            str(root / "target" / "classes"),
            str(root / "target" / "driver-classes"),
            *_deps(tmp_path),
        ]
    )
    # JVM log lines go to stderr (stdout is the protocol); a crash report goes to the results
    # folder (local only), never the working directory; never the test classes or resources.
    error_file = tmp_path / "results" / "driver-stderr" / "hs_err_%p.log"
    assert built.command == [
        "java",
        *JVM_LOG_FLAGS,
        f"-XX:ErrorFile={error_file}",
        "-cp",
        classpath,
        DRIVER_CLASS,
    ]
    assert error_file.parent.is_dir()  # made before the JVM starts, or it would fall back
    assert "test-classes" not in classpath
    kwargs = built.kwargs
    assert kwargs["environ"] is environ
    assert kwargs["name"] == "java"
    assert kwargs["referee_client_id"] == "TEST01"
    assert kwargs["secrets"] == referee_secrets(Referee())
    assert kwargs["reply_timeout"] == default_reply_timeout(ClientConfig())
    log = kwargs["stderr_log"]
    assert tmp_path / "results" in log.parents
    assert "java" in log.name and log.suffix == ".jsonl"


def test_build_java_gives_a_fresh_random_nonce_never_on_the_command_line(
    recorded: type[Recorded], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _fresh_java(tmp_path)
    _build(root, tmp_path)
    _build(root, tmp_path)
    first, second = (item.kwargs["nonce"] for item in recorded.made)
    assert re.fullmatch(r"[0-9a-f]{32}", first) and first != second
    assert first not in repr(recorded.made[0].command)
    monkeypatch.setattr(sdk_select.secrets, "token_hex", lambda n=32: "cd" * 16)
    _build(root, tmp_path)
    assert recorded.made[-1].kwargs["nonce"] == "cd" * 16


def test_build_java_passes_the_switch_rate_to_the_driver(
    recorded: type[Recorded], tmp_path: Path
) -> None:
    """Mock-session design §9 R1, as for JavaScript: with the owner's rate switch on, the Java
    driver's client uses the harness client's rate (``TRADESMART_LIVE_DRIVER_ORDER_RATE``);
    without it, nothing."""
    root = _fresh_java(tmp_path)
    switch = {"TRADESMART_ENV": "uat", mock_session.RATE_ENV: "600 orders per minute in mock "
              "session 2026-11-14"}  # fmt: skip
    fast = Referee()
    fast.config = ClientConfig(order_rate_limit_per_minute=600)
    sdk_select.build_java(
        fast,  # type: ignore[arg-type]
        switch,
        java_root=root,
        results_root=tmp_path / "results",
    )
    _build(root, tmp_path / "results", {"TRADESMART_ENV": "uat"})
    on, off = recorded.made
    assert on.kwargs["order_rate"] == 600
    assert off.kwargs["order_rate"] is None
    assert on.kwargs["reply_timeout"] == default_reply_timeout(ClientConfig())  # max-wait cap


def test_the_registered_java_factory_uses_the_java_root_and_results_root(
    recorded: type[Recorded], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _fresh_java(tmp_path)
    monkeypatch.setattr(sdk_select, "JAVA_ROOT", root)
    monkeypatch.setattr(sdk_select, "RESULTS_ROOT", tmp_path / "results")
    sdk_select.build_sdk("java", Referee(), {})  # type: ignore[arg-type]
    (built,) = recorded.made
    assert built.command[-1] == DRIVER_CLASS
    assert str(root / "target" / "driver-classes") in built.command[-2]
    assert tmp_path / "results" in built.kwargs["stderr_log"].parents


def test_the_default_java_root_is_sdk_java_in_the_repository() -> None:
    assert sdk_select.JAVA_ROOT == sdk_select.REPO / "sdk-java"


@pytest.mark.parametrize("missing", ["target/driver.classpath", DRIVER_CLASS_FILE, "pom.xml"])
def test_build_java_refuses_a_missing_build_before_any_process(
    recorded: type[Recorded], tmp_path: Path, missing: str
) -> None:
    root = _fresh_java(tmp_path)
    (root / missing).unlink()
    reason = _refused(root, tmp_path, recorded)
    assert "not built" in reason
    assert sdk_select.JAVA_BUILD_COMMAND in reason and "sdk-java" in reason


def test_a_driver_class_only_in_test_classes_is_not_a_build(
    recorded: type[Recorded], tmp_path: Path
) -> None:
    root = _fresh_java(tmp_path)
    old = root / "target" / "test-classes" / DRIVER_CLASS_FILE.split("/", 2)[2]
    old.parent.mkdir(parents=True)
    (root / DRIVER_CLASS_FILE).rename(old)
    assert "not built" in _refused(root, tmp_path, recorded)


@pytest.mark.parametrize("source", ["src/main/java/A.java", "src/test/java/B.java", "pom.xml"])
@pytest.mark.parametrize("built", [DRIVER_CLASS_FILE, "target/driver.classpath"])
def test_build_java_refuses_a_build_older_than_the_sources_or_the_pom(
    recorded: type[Recorded], tmp_path: Path, source: str, built: str
) -> None:
    root = _fresh_java(tmp_path)
    # Sources and pom.xml are at 1_000: only the one file changed at 1_500 is newer than the
    # older of the two build outputs (1_200), which is what counts.
    _set_mtime(root / built, 1_200)
    _set_mtime(root / source, 1_500)
    reason = _refused(root, tmp_path, recorded)
    assert "older than" in reason
    assert f"({source} changed after it)" in reason  # names the newest changed file
    assert sdk_select.JAVA_BUILD_COMMAND in reason


@pytest.mark.parametrize("folder", ["target/classes", "target/driver-classes"])
def test_build_java_refuses_the_test_only_resolver_service_on_the_classpath(
    recorded: type[Recorded], tmp_path: Path, folder: str
) -> None:
    root = _fresh_java(tmp_path)
    service = root / folder / SERVICE
    service.parent.mkdir(parents=True)
    service.write_text("in.tradesmartonline.sdk.LoopbackOnlyResolverProvider\n", encoding="utf-8")
    reason = _refused(root, tmp_path, recorded)
    assert "java.net.spi.InetAddressResolverProvider" in reason
    assert sdk_select.JAVA_BUILD_COMMAND in reason


def test_build_java_refuses_a_classpath_jar_holding_the_resolver_service(
    recorded: type[Recorded], tmp_path: Path
) -> None:
    root = _fresh_java(tmp_path)
    jar = Path(_deps(tmp_path)[1])
    jar.unlink()
    _jar(jar, SERVICE)
    reason = _refused(root, tmp_path, recorded)
    assert jar.name in reason and "java.net.spi.InetAddressResolverProvider" in reason
    assert sdk_select.JAVA_BUILD_COMMAND in reason


def test_build_java_refuses_a_classpath_jar_that_cannot_be_read_as_a_jar(
    recorded: type[Recorded], tmp_path: Path
) -> None:
    root = _fresh_java(tmp_path)
    jar = Path(_deps(tmp_path)[0])
    jar.write_bytes(b"not a zip file")
    reason = _refused(root, tmp_path, recorded)
    assert jar.name in reason and "cannot be read as a jar (BadZipFile)" in reason
    assert sdk_select.JAVA_DEPS_COMMAND in reason


@pytest.mark.parametrize("name", ["_JAVA_OPTIONS", "JAVA_TOOL_OPTIONS", "JDK_JAVA_OPTIONS"])
@pytest.mark.parametrize("value", ["-Xlog:all=warning:stdout", "-XX:+PrintFlagsFinal", ""])
def test_build_java_refuses_a_jvm_options_variable_in_the_drivers_environment(
    recorded: type[Recorded], tmp_path: Path, name: str, value: str
) -> None:
    root = _fresh_java(tmp_path)
    with pytest.raises(safety.Refusal) as caught:
        _build(root, tmp_path, {"TRADESMART_ENV": "uat", name: value})
    assert recorded.made == []  # no driver, no process
    assert name in caught.value.reason
    assert value not in caught.value.reason or not value  # the value is never echoed


def test_the_jvm_options_check_is_for_the_java_driver_only(
    recorded: type[Recorded], tmp_path: Path
) -> None:
    js = tmp_path / "js-tree"  # a stand-in JavaScript tree with a fresh build
    (js / "src").mkdir(parents=True)
    (js / "dist").mkdir()
    (js / "dist" / "index.js").write_text("export {};\n", encoding="utf-8")
    sdk_select.build_javascript(
        Referee(),  # type: ignore[arg-type]
        {"JAVA_TOOL_OPTIONS": "-Xmx1g"},
        js_root=js,
        results_root=tmp_path,
    )
    assert len(recorded.made) == 1


@pytest.mark.parametrize("text", ["", "  \n", os.pathsep, f" {os.pathsep} {os.pathsep}\n"])
def test_build_java_refuses_a_classpath_file_without_entries(
    recorded: type[Recorded], tmp_path: Path, text: str
) -> None:
    root = _fresh_java(tmp_path)
    (root / "target" / "driver.classpath").write_text(text, encoding="utf-8")
    _set_mtime(root / "target" / "driver.classpath", 2_000)
    reason = _refused(root, tmp_path, recorded)
    assert "driver.classpath" in reason
    assert sdk_select.JAVA_DEPS_COMMAND in reason and sdk_select.JAVA_BUILD_COMMAND in reason


@pytest.mark.parametrize("bad", ["relative/lib.jar", "MISSING", "DIRECTORY"])
def test_build_java_refuses_a_classpath_entry_that_is_not_an_existing_absolute_file(
    recorded: type[Recorded], tmp_path: Path, bad: str
) -> None:
    root = _fresh_java(tmp_path)
    if bad == "MISSING":  # e.g. an empty sdk-java_m2 volume
        bad = str(tmp_path / "m2" / "repository" / "gone.jar")
    elif bad == "DIRECTORY":
        bad = str(root / "target" / "test-classes")
        Path(bad).mkdir(parents=True)
    path = root / "target" / "driver.classpath"
    path.write_text(path.read_text(encoding="utf-8") + os.pathsep + bad, encoding="utf-8")
    _set_mtime(path, 2_000)
    reason = _refused(root, tmp_path, recorded)
    assert bad in reason
    assert sdk_select.JAVA_DEPS_COMMAND in reason and sdk_select.JAVA_BUILD_COMMAND in reason


@pytest.mark.parametrize(
    ("sep", "text", "entries"),
    [
        pytest.param(":", "/m2/a.jar:/m2/b.jar\n", ["/m2/a.jar", "/m2/b.jar"], id="posix"),
        pytest.param(":", " : /m2/a.jar ::\n", ["/m2/a.jar"], id="posix-blanks"),
        pytest.param(
            ";",
            "C:\\Users\\runneradmin\\.m2\\a.jar;D:\\m2\\b.jar\r\n",
            ["C:\\Users\\runneradmin\\.m2\\a.jar", "D:\\m2\\b.jar"],
            id="windows-drive-letters",
        ),
        pytest.param(";", " ; C:\\m2\\a.jar ;;\r\n", ["C:\\m2\\a.jar"], id="windows-blanks"),
    ],
)
def test_classpath_entries_split_on_the_platform_separator(
    monkeypatch: pytest.MonkeyPatch, sep: str, text: str, entries: list[str]
) -> None:
    # Maven's build-classpath joins with the build machine's separator (`;` on Windows, where a
    # `:` split would cut `C:\...` at its drive letter); the harness reads it on that machine.
    monkeypatch.setattr(os, "pathsep", sep)
    assert sdk_select._classpath_entries(text) == entries


def test_build_java_reads_and_joins_the_classpath_with_the_windows_separator(
    recorded: type[Recorded], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Windows simulated on any OS: the file written and the `-cp` joined with `;`.
    monkeypatch.setattr(os, "pathsep", ";")
    root = _fresh_java(tmp_path)
    assert ";" in (root / "target" / "driver.classpath").read_text(encoding="utf-8")
    _build(root, tmp_path / "results")
    (built,) = recorded.made
    cp = built.command[built.command.index("-cp") + 1]
    assert cp.split(";") == [
        str(root / "target" / "classes"),
        str(root / "target" / "driver-classes"),
        *_deps(tmp_path),
    ]


def test_build_java_refuses_a_classpath_file_that_is_not_utf8_text(
    recorded: type[Recorded], tmp_path: Path
) -> None:
    root = _fresh_java(tmp_path)
    (root / "target" / "driver.classpath").write_bytes(b"\xff\xfe\x00not text")
    _set_mtime(root / "target" / "driver.classpath", 2_000)
    reason = _refused(root, tmp_path, recorded)
    assert "cannot be examined (UnicodeDecodeError)" in reason


def test_build_java_refuses_when_a_file_cannot_be_examined(
    recorded: type[Recorded], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _fresh_java(tmp_path)

    def broken(self: Path, *args: Any, **kwargs: Any) -> Any:
        raise PermissionError("denied")

    monkeypatch.setattr(Path, "rglob", broken)
    assert "cannot be examined (PermissionError)" in _refused(root, tmp_path, recorded)


def test_build_java_refuses_when_the_classpath_file_goes_away_after_the_check(
    recorded: type[Recorded], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _fresh_java(tmp_path)
    checked = sdk_select.java_build_refusal

    def check_then_remove(java_root: Path) -> str | None:
        reason = checked(java_root)
        (java_root / "target" / "driver.classpath").unlink()
        return reason

    monkeypatch.setattr(sdk_select, "java_build_refusal", check_then_remove)
    reason = _refused(root, tmp_path, recorded)
    assert "cannot be read (FileNotFoundError)" in reason


def test_the_java_build_and_deps_commands_are_the_documented_ones() -> None:
    assert sdk_select.JAVA_BUILD_COMMAND == (
        "docker compose run --rm dev ./mvnw -o -B -Pdriver clean test-compile"
    )
    assert sdk_select.JAVA_DEPS_COMMAND == "docker compose run --rm deps"
