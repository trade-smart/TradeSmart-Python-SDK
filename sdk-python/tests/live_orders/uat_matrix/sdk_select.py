"""Which SDKs the matrix runs: ``TRADESMART_LIVE_SDKS`` and the ordered registry.

- unset or blank: ``python`` only (today's behaviour);
- ``all``: every registered SDK, in registry order;
- a comma list: those SDKs, in the order given, each once;
- an unknown name (or an empty item): refused (``Refusal``), naming the known ones.

The registry maps a name to a factory ``(client, environ) -> SdkUnderTest``. It holds ``python``
(in process), then ``javascript``, ``java``, ``dotnet``, ``go`` and ``rust`` (driver processes,
``specifications/live-driver.md``). Reading the variable never starts anything: a factory runs only
once every harness gate has passed (``gate.matrix_session``).

**The drivers come from the driver store** (``driver_store``): one folder per build, labelled with a
fingerprint of the source it was built from. ``stored_driver`` refuses, before any process starts
and naming the build command, when the store holds no build of exactly the source in this checkout,
when a stored file is not as it was built, or when the driver program is missing or (Java, Go,
Rust) unsafe or not executable. A factory then builds ``DriverSdk`` with a fresh random nonce
(``secrets.token_hex``, passed to the child only, never logged), the reply timeout derived from the
referee client's own ``ClientConfig``, the referee's account id and secrets (so the driver's stderr
and error texts are masked), a stderr log file under the results folder, and, with the owner's
mock-only rate switch on, the referee client's ``order_rate_limit_per_minute`` as the driver's
``order_rate``.

- JavaScript: ``node <store>/tests/live_orders/driver.ts`` (Node's native type stripping) on the
  built SDK and the production packages stored beside it.
- Java: ``java -Xlog:disable -Xlog:all=warning:stderr -XX:+DisplayVMOutputToStderr
  -XX:ErrorFile=<results>/driver-stderr/hs_err_%p.log -cp <store>/classes:<store>/driver-classes:
  <store>/lib/*.jar in.tradesmartonline.sdk.liveorders.Driver`` (the jars named one by one). The
  driver package is compiled on its own (never the test classes or test resources: the SDK tests'
  loopback-only resolver would block every request; a build that holds it is refused). A JVM options
  variable in the driver's environment refuses.
- .NET: ``dotnet <store>/driver/TradeSmart.LiveDriver.dll`` (framework-dependent; the image has the
  runtime). A .NET host variable that loads foreign code or redirects output refuses.
- Go and Rust: the static binary ``<store>/livedriver`` alone.
"""

from __future__ import annotations

import contextlib
import os
import secrets
import zipfile
from collections.abc import Callable, Mapping
from datetime import UTC, datetime
from pathlib import Path

from tests.live_orders import mock_session
from tests.live_orders.safety import Refusal
from tests.live_orders.uat_matrix import driver_store
from tests.live_orders.uat_matrix.driver_process import DriverSdk, default_reply_timeout
from tests.live_orders.uat_matrix.gate import RESULTS_ROOT
from tests.live_orders.uat_matrix.sdk_under_test import PythonSdk, SdkUnderTest, referee_secrets
from tradesmart import TradeSmart

SDKS_ENV = "TRADESMART_LIVE_SDKS"
DEFAULT = "python"

# The names are the driver store's. Every path below is inside a stored build (its ``files``).
JS_NAME = "javascript"
JS_DRIVER = Path("tests", "live_orders", "driver.ts")

JAVA_NAME = "java"
JAVA_DRIVER_CLASS = "in.tradesmartonline.sdk.liveorders.Driver"
JAVA_SDK_CLASSES = Path("classes")
# The driver package compiled on its own (the ``driver`` profile): no test resources, so no
# test-only service file (the loopback-only resolver) reaches the driver's classpath.
JAVA_DRIVER_CLASSES = Path("driver-classes")
# The runtime-scope dependency jars.
JAVA_LIBRARIES = Path("lib")
# A folder or jar on the driver's classpath holding this file is refused: it is the SDK tests'
# network guard, which would block every request of a live run.
JAVA_RESOLVER_SERVICE = Path("META-INF", "services", "java.net.spi.InetAddressResolverProvider")
# JVM output never on stdout, the protocol: unified-logging lines (CDS, warnings) and the VM's own
# console output (a fatal-error banner, a SIGQUIT thread dump) go to stderr.
JAVA_LOG_FLAGS: tuple[str, str, str] = (
    "-Xlog:disable",
    "-Xlog:all=warning:stderr",
    "-XX:+DisplayVMOutputToStderr",
)
# A JVM crash report (``-XX:ErrorFile``) goes under the results folder (local only, never public),
# not into the working directory; ``%p`` is the process id.
JAVA_ERROR_FILE = Path("driver-stderr", "hs_err_%p.log")
# Variables the JVM reads options from; any of them could reopen output on stdout
# (``-Xlog:...:stdout``, ``-XX:+PrintFlagsFinal``), so the Java driver refuses to start with one.
JAVA_OPTION_VARIABLES: tuple[str, str, str] = (
    "_JAVA_OPTIONS",
    "JAVA_TOOL_OPTIONS",
    "JDK_JAVA_OPTIONS",
)

DOTNET_NAME = "dotnet"
# Framework-dependent: started with ``dotnet <dll>``.
DOTNET_DRIVER_DLL = Path("driver", "TradeSmart.LiveDriver.dll")
# Variables the .NET host or runtime reads that load foreign code into the driver process (startup
# hooks, a profiler, additional dependencies) or redirect the host's output (a trace file); such
# code or output could reach stdout (the protocol), so the .NET driver refuses to start with one in
# its environment. ``DOTNET_OPTION_PREFIXES`` adds every name that starts with one of its entries:
# every ``CORECLR_*`` name (the platform-suffixed profiler paths such as
# ``CORECLR_PROFILER_PATH_64``, the .NET 7+ notification profilers
# ``CORECLR_ENABLE_NOTIFICATION_PROFILERS`` and ``CORECLR_NOTIFICATION_PROFILERS*``, and whatever a
# later runtime adds; the driver needs none).
DOTNET_OPTION_VARIABLES: tuple[str, ...] = (
    "DOTNET_STARTUP_HOOKS",
    "CORECLR_ENABLE_PROFILING",
    "CORECLR_PROFILER",
    "CORECLR_PROFILER_PATH",
    "DOTNET_ADDITIONAL_DEPS",
    "COREHOST_TRACEFILE",
)
DOTNET_OPTION_PREFIXES: tuple[str, ...] = ("CORECLR_",)

# Static binaries: the live-testing image needs no Go or Rust toolchain.
GO_NAME = "go"
GO_DRIVER_BINARY = Path("livedriver")
RUST_NAME = "rust"
RUST_DRIVER_BINARY = Path("livedriver")


def _dotnet_option_variables(environ: Mapping[str, str]) -> list[str]:
    """The refused .NET host variables present in ``environ`` (names only, never values): the
    names of ``DOTNET_OPTION_VARIABLES`` in that order, then the prefixed names, sorted."""
    named = [name for name in DOTNET_OPTION_VARIABLES if name in environ]
    prefixed = sorted(
        name for name in environ if name not in named and name.startswith(DOTNET_OPTION_PREFIXES)
    )
    return [*named, *prefixed]


Factory = Callable[[TradeSmart, Mapping[str, str]], SdkUnderTest]


def _java_problem(files: Path) -> str | None:
    """Why a stored Java build cannot run the driver, or ``None``."""
    driver = (files / JAVA_DRIVER_CLASSES).joinpath(*JAVA_DRIVER_CLASS.split("."))
    if not driver.with_suffix(".class").is_file():
        return f"it has no {JAVA_DRIVER_CLASS}"
    guard = (
        f"holds {JAVA_RESOLVER_SERVICE.as_posix()} (the SDK tests' network guard, which would "
        "block every request of the driver)"
    )
    for folder in (JAVA_SDK_CLASSES, JAVA_DRIVER_CLASSES):
        if (files / folder / JAVA_RESOLVER_SERVICE).exists():
            return f"its {folder} folder {guard}"
    jars = _java_jars(files)
    if not jars:
        return f"its {JAVA_LIBRARIES} folder holds no dependency jar"
    for path in jars:
        try:
            with zipfile.ZipFile(path) as jar:
                held = JAVA_RESOLVER_SERVICE.as_posix() in jar.namelist()
        except zipfile.BadZipFile as exc:
            return f"its {path.name} cannot be read as a jar ({type(exc).__name__})"
        if held:
            return f"its {path.name} {guard}"
    return None


def _java_jars(files: Path) -> list[Path]:
    return sorted((files / JAVA_LIBRARIES).glob("*.jar"))


def _program_problem(name: str, files: Path) -> str | None:
    """Why the driver program of a stored build cannot be started, or ``None``."""
    if name == JAVA_NAME:
        return _java_problem(files)
    program = {
        JS_NAME: JS_DRIVER,
        DOTNET_NAME: DOTNET_DRIVER_DLL,
        GO_NAME: GO_DRIVER_BINARY,
        RUST_NAME: RUST_DRIVER_BINARY,
    }[name]
    if not (files / program).is_file():
        return f"it has no {program.as_posix()}"
    if name in {GO_NAME, RUST_NAME} and not os.access(files / program, os.X_OK):
        return f"its {program.as_posix()} is not executable"
    return None


def stored_driver(name: str) -> Path:
    """The ``files`` folder of the stored driver built from exactly this checkout's source. Refuses
    (``Refusal``, naming the build command) when there is none or it cannot be started; a file that
    cannot be examined is a refusal, never a traceback."""
    how = driver_store.build_command(name)
    try:
        files = driver_store.lookup(name)
        problem = _program_problem(name, files)
    except driver_store.StoreError as exc:
        raise Refusal(f"{exc}; refusing") from exc
    except OSError as exc:
        raise Refusal(
            f"the stored {name} driver cannot be examined ({type(exc).__name__}); {how}; refusing"
        ) from exc
    if problem is not None:
        raise Refusal(f"the stored {name} driver ({files}) cannot run: {problem}; {how}; refusing")
    return files


def build_javascript(
    client: TradeSmart, environ: Mapping[str, str], *, results_root: Path | None = None
) -> SdkUnderTest:
    """The JavaScript SDK under test: a ``DriverSdk`` on the stored driver program (see the module
    docstring). Refuses (``Refusal``) before any process starts."""
    command = ["node", str(stored_driver(JS_NAME) / JS_DRIVER)]
    return _driver_sdk(command, JS_NAME, client, environ, results_root)


def _driver_sdk(
    command: list[str],
    name: str,
    client: TradeSmart,
    environ: Mapping[str, str],
    results_root: Path | None,
) -> SdkUnderTest:
    """A ``DriverSdk`` on ``command``: a fresh random nonce, the reply timeout from the referee
    client's ``ClientConfig``, the referee's account id and secrets, and a stderr log file under
    the results folder (the module docstring)."""
    root = results_root if results_root is not None else RESULTS_ROOT
    stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%S%fZ")
    # The owner's mock-only rate switch is on (the gate checked it and that the referee client
    # carries its rate): the driver's client uses the same rate, through its environment.
    order_rate = (
        client.config.order_rate_limit_per_minute if mock_session.RATE_ENV in environ else None
    )
    return DriverSdk(
        command,
        nonce=secrets.token_hex(16),
        environ=environ,
        reply_timeout=default_reply_timeout(client.config),
        referee_client_id=client.client_id,
        name=name,
        secrets=referee_secrets(client),
        stderr_log=root / "driver-stderr" / f"{name}-{stamp}.jsonl",
        order_rate=order_rate,
    )


def java_command(files: Path, results_root: Path | None = None) -> list[str]:
    """The command of the module docstring for a stored build. The log flags keep every JVM log
    line and the VM's console output off stdout, the protocol channel; a crash report goes under
    ``results_root`` (``RESULTS_ROOT`` when ``None``)."""
    classpath = [files / JAVA_SDK_CLASSES, files / JAVA_DRIVER_CLASSES, *_java_jars(files)]
    root = results_root if results_root is not None else RESULTS_ROOT
    return [
        "java",
        *JAVA_LOG_FLAGS,
        f"-XX:ErrorFile={root / JAVA_ERROR_FILE}",
        "-cp",
        os.pathsep.join(str(entry) for entry in classpath),
        JAVA_DRIVER_CLASS,
    ]


def build_java(
    client: TradeSmart, environ: Mapping[str, str], *, results_root: Path | None = None
) -> SdkUnderTest:
    """The Java SDK under test: a ``DriverSdk`` on the stored driver class. Refuses (``Refusal``)
    before any process starts when the stored build is missing or unsafe (``stored_driver``), or
    when the environment it would pass to the driver holds a JVM options variable
    (``JAVA_OPTION_VARIABLES``: the JVM reads them, and they can put output on stdout, the protocol
    channel)."""
    for variable in JAVA_OPTION_VARIABLES:
        if variable in environ:
            raise Refusal(
                f"{variable} is set; the Java driver never runs with a JVM options variable (it "
                "could put JVM output on stdout, the protocol): unset it in the shell that starts "
                "the matrix; refusing"
            )
    command = java_command(stored_driver(JAVA_NAME), results_root)
    # The crash report's folder exists before the JVM starts (else HotSpot writes the report into
    # the working directory); best effort, as the stderr log's own folder.
    root = results_root if results_root is not None else RESULTS_ROOT
    with contextlib.suppress(OSError):
        (root / JAVA_ERROR_FILE).parent.mkdir(parents=True, exist_ok=True)
    return _driver_sdk(command, JAVA_NAME, client, environ, results_root)


def build_dotnet(
    client: TradeSmart, environ: Mapping[str, str], *, results_root: Path | None = None
) -> SdkUnderTest:
    """The .NET SDK under test: a ``DriverSdk`` on ``dotnet <the stored driver dll>``. Refuses
    (``Refusal``) before any process starts when the environment it would pass to the driver holds a
    .NET host variable that loads foreign code or redirects the host's output
    (``DOTNET_OPTION_VARIABLES``, ``DOTNET_OPTION_PREFIXES``: such code or output could reach
    stdout, the protocol channel), or when no stored build can be used (``stored_driver``)."""
    found = _dotnet_option_variables(environ)
    if found:
        raise Refusal(
            f"{found[0]} is set; the .NET driver never runs with it (it loads foreign code into "
            "the driver or redirects the host's output, which could write to stdout, the "
            "protocol): unset it in the shell that starts the matrix; refusing"
        )
    command = ["dotnet", str(stored_driver(DOTNET_NAME) / DOTNET_DRIVER_DLL)]
    return _driver_sdk(command, DOTNET_NAME, client, environ, results_root)


def build_go(
    client: TradeSmart, environ: Mapping[str, str], *, results_root: Path | None = None
) -> SdkUnderTest:
    """The Go SDK under test: a ``DriverSdk`` on the stored static binary. Refuses (``Refusal``)
    before any process starts when no stored build can be used (``stored_driver``)."""
    command = [str(stored_driver(GO_NAME) / GO_DRIVER_BINARY)]
    return _driver_sdk(command, GO_NAME, client, environ, results_root)


def build_rust(
    client: TradeSmart, environ: Mapping[str, str], *, results_root: Path | None = None
) -> SdkUnderTest:
    """The Rust SDK under test: a ``DriverSdk`` on the stored static binary. Refuses (``Refusal``)
    before any process starts when no stored build can be used (``stored_driver``)."""
    command = [str(stored_driver(RUST_NAME) / RUST_DRIVER_BINARY)]
    return _driver_sdk(command, RUST_NAME, client, environ, results_root)


def _python(client: TradeSmart, environ: Mapping[str, str]) -> SdkUnderTest:
    return PythonSdk(client)


# One ordered registry; the order is the order of ``all``.
REGISTRY: dict[str, Factory] = {
    DEFAULT: _python,
    JS_NAME: build_javascript,
    JAVA_NAME: build_java,
    DOTNET_NAME: build_dotnet,
    GO_NAME: build_go,
    RUST_NAME: build_rust,
}


def selected_sdks(environ: Mapping[str, str]) -> list[str]:
    """The SDK names to run, from ``TRADESMART_LIVE_SDKS`` (see the module docstring)."""
    known = list(REGISTRY)
    raw = environ.get(SDKS_ENV, "").strip()
    if not raw:
        return [DEFAULT]
    if raw.lower() == "all":
        return known
    chosen: list[str] = []
    for item in (part.strip() for part in raw.split(",")):
        if item not in REGISTRY:
            shown = repr(item) if item else "an empty item"
            raise Refusal(
                f"{SDKS_ENV} names {shown}, which is not a known SDK; known: {', '.join(known)} "
                f"(or 'all'); refusing"
            )
        if item not in chosen:
            chosen.append(item)
    return chosen


def build_sdk(name: str, client: TradeSmart, environ: Mapping[str, str]) -> SdkUnderTest:
    """The ``SdkUnderTest`` for a registered name, on the session's Python client."""
    if name not in REGISTRY:
        raise Refusal(f"unknown SDK {name!r}; known: {', '.join(REGISTRY)}; refusing")
    return REGISTRY[name](client, environ)
