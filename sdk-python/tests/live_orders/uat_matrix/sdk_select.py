"""Which SDKs the matrix runs: ``TRADESMART_LIVE_SDKS`` and the ordered registry.

- unset or blank: ``python`` only (today's behaviour);
- ``all``: every registered SDK, in registry order;
- a comma list: those SDKs, in the order given, each once;
- an unknown name (or an empty item): refused (``Refusal``), naming the known ones.

The registry maps a name to a factory ``(client, environ) -> SdkUnderTest``. It holds ``python``
(in process), then ``javascript``, ``java``, ``dotnet`` and ``go`` (driver processes,
``specifications/live-driver.md``). Reading the variable never starts anything: a factory runs only
once every harness gate has passed (``gate.matrix_session``).

The JavaScript driver is ``sdk-javascript/tests/live_orders/driver.ts``, run by Node's native type
stripping against the BUILT SDK (``sdk-javascript/dist``). ``build_javascript`` refuses to start
it when any file under ``sdk-javascript/src`` is newer than ``dist/index.js`` (a stale build would
test the wrong code), then builds ``DriverSdk`` with a fresh random nonce (``secrets.token_hex``,
passed to the child only, never logged), the reply timeout derived from the referee client's own
``ClientConfig``, the referee's account id and secrets (so the driver's stderr and error texts are
masked), a stderr log file under the results folder, and, with the owner's mock-only rate switch
on, the referee client's ``order_rate_limit_per_minute`` as the driver's ``order_rate``.

The Java driver is ``in.tradesmartonline.sdk.liveorders.Driver``, compiled on its own into
``sdk-java/target/driver-classes`` (never the test classes or test resources: the SDK tests'
loopback-only resolver would block every request). It is started as ``java -Xlog:disable
-Xlog:all=warning:stderr -XX:+DisplayVMOutputToStderr -XX:ErrorFile=<results>/driver-stderr/
hs_err_%p.log -cp <target/classes:target/driver-classes:the runtime jars of
target/driver.classpath> in.tradesmartonline.sdk.liveorders.Driver`` (the entries joined, and the
classpath file read, with the platform's ``os.pathsep``; JVM log lines and VM output never on
stdout, the protocol; a crash report under the results folder). ``build_java`` refuses
to start it when the build is missing, stale against ``src/`` or ``pom.xml``, names a jar that is
not there, or puts the resolver service file on the classpath (``java_build_refusal``; each
refusal names the command to run), then builds ``DriverSdk`` exactly as for JavaScript.

The .NET driver is the console app ``sdk-dotnet/tests/TradeSmart.LiveDriver``, built in Release
(``tests/TradeSmart.LiveDriver/bin/Release/net10.0/TradeSmart.LiveDriver.dll``) and started as
``dotnet <that dll>``. ``build_dotnet`` refuses to start it when its environment holds a .NET host
variable that loads foreign code or redirects the host's output (``DOTNET_STARTUP_HOOKS``, the
``CORECLR_*`` profiler variables, ``DOTNET_ADDITIONAL_DEPS``, ``COREHOST_TRACEFILE``:
``DOTNET_OPTION_VARIABLES`` and ``DOTNET_OPTION_PREFIXES``), or when the dll or a root build file
(``Directory.Build.props``, ``Directory.Packages.props``, ``global.json``) is missing, or any file
under ``sdk-dotnet/src`` or ``tests/TradeSmart.LiveDriver``, or a root build file, is newer than
the dll (``bin/`` and ``obj/`` folders are build outputs, never sources: a build writes some of
them after the dll), naming the build command (``dotnet_build_refusal``; a ``--no-incremental``
build, which always rewrites the dll), then builds ``DriverSdk`` exactly as for JavaScript.

The Go driver is the static binary ``sdk-go/bin/livedriver`` (``CGO_ENABLED=0``, built from
``sdk-go/tests/livedriver`` with the ``livedriver`` build tag; the live-testing image needs no Go
toolchain), started as that path alone. ``build_go`` refuses to start it when the binary is missing
or not executable, or any ``*.go`` file, ``go.mod`` or ``go.sum`` under ``sdk-go/`` outside ``bin/``
is newer than it, naming the build command (``go_build_refusal``), then builds ``DriverSdk``
exactly as for JavaScript.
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
from tests.live_orders.uat_matrix.driver_process import DriverSdk, default_reply_timeout
from tests.live_orders.uat_matrix.gate import RESULTS_ROOT
from tests.live_orders.uat_matrix.sdk_under_test import PythonSdk, SdkUnderTest, referee_secrets
from tradesmart import TradeSmart

SDKS_ENV = "TRADESMART_LIVE_SDKS"
DEFAULT = "python"

# sdk-python/tests/live_orders/uat_matrix/sdk_select.py -> the repository root (``/repo`` in the
# live-testing image).
REPO = Path(__file__).resolve().parents[4]
JS_ROOT = REPO / "sdk-javascript"
JS_COMMAND: tuple[str, str] = (
    "node",
    str(JS_ROOT / "tests" / "live_orders" / "driver.ts"),
)
JS_NAME = "javascript"

JAVA_ROOT = REPO / "sdk-java"
JAVA_NAME = "java"
JAVA_DRIVER_CLASS = "in.tradesmartonline.sdk.liveorders.Driver"
# The driver package compiled on its own (the ``driver`` profile): no test resources, so no
# test-only service file (the loopback-only resolver) reaches the driver's classpath.
JAVA_DRIVER_CLASSES = Path("target", "driver-classes")
JAVA_DRIVER_CLASS_FILE = Path(JAVA_DRIVER_CLASSES, *JAVA_DRIVER_CLASS.split(".")).with_suffix(
    ".class"
)
JAVA_SDK_CLASSES = Path("target", "classes")
# Runtime-scope dependency jars, Maven's ``dependency:build-classpath`` output: entries joined by
# the path separator of the machine that builds (``:`` in the Linux containers, ``;`` on Windows,
# where a ``:`` split would cut ``C:\...`` at its drive letter). The harness reads the file, and
# starts ``java``, on that same machine, so both use ``os.pathsep`` (read at call time).
JAVA_CLASSPATH_FILE = Path("target", "driver.classpath")
# A folder on the driver's classpath holding this file is refused: it is the SDK tests' network
# guard, which would block every request of a live run.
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
# Builds the driver classes and writes the classpath file (the ``driver`` profile), from sdk-java/;
# ``clean`` so the outputs are always rewritten (their times are what the freshness check reads).
JAVA_BUILD_COMMAND = "docker compose run --rm dev ./mvnw -o -B -Pdriver clean test-compile"
# Fills the sdk-java Maven cache (the ``sdk-java_m2`` volume; with network), from sdk-java/.
JAVA_DEPS_COMMAND = "docker compose run --rm deps"

# The .NET SDK's folder (a Python name only; not the runtime's own ``DOTNET_ROOT`` variable).
DOTNET_ROOT = REPO / "sdk-dotnet"
DOTNET_NAME = "dotnet"
DOTNET_DRIVER_PROJECT = Path("tests", "TradeSmart.LiveDriver")
# The driver's Release build output (framework-dependent: started with ``dotnet <dll>``).
DOTNET_DRIVER_DLL = Path(
    DOTNET_DRIVER_PROJECT, "bin", "Release", "net10.0", "TradeSmart.LiveDriver.dll"
)
# The folders whose files the driver is built from (the SDK's projects, the driver project).
DOTNET_SOURCES: tuple[Path, Path] = (Path("src"), DOTNET_DRIVER_PROJECT)
# The build files at the sdk-dotnet root that every project's build reads (the counterpart of
# Java's pom.xml): each must exist, and one newer than the dll makes the build stale.
DOTNET_BUILD_FILES: tuple[Path, Path, Path] = (
    Path("Directory.Build.props"),
    Path("Directory.Packages.props"),
    Path("global.json"),
)
# Build output folders, at any depth: never sources (a build writes some of them after the dll).
DOTNET_OUTPUT_FOLDERS = frozenset({"bin", "obj"})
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
# Builds the driver (and the SDK it references), from sdk-dotnet/; the packages come from the NuGet
# volume that the sdk-dotnet project's ``deps`` service fills. ``--no-incremental`` (as Java's
# ``clean``): an incremental build does not rewrite the driver dll after an implementation-only
# change in a referenced project (projects reference each other through reference assemblies),
# so the freshness check would keep refusing a build that is current.
DOTNET_BUILD_COMMAND = (
    "docker compose run --rm dev dotnet build tests/TradeSmart.LiveDriver -c Release --no-restore"
    " --no-incremental"
)

GO_ROOT = REPO / "sdk-go"
GO_NAME = "go"
# The driver binary, static (``CGO_ENABLED=0``): the live-testing image needs no Go toolchain.
GO_DRIVER_BINARY = Path("bin", "livedriver")
# The build output folder at the sdk-go root: never sources.
GO_OUTPUT_FOLDER = "bin"
# The files the binary is built from (any depth under sdk-go/, outside ``bin/``).
GO_SOURCE_NAMES = frozenset({"go.mod", "go.sum"})
GO_SOURCE_SUFFIX = ".go"
# Builds the driver binary, from sdk-go/; the modules come from the sdk-go module cache volume.
GO_BUILD_COMMAND = (
    'docker compose run --rm dev sh -c "CGO_ENABLED=0 go build -tags livedriver -trimpath -o '
    'bin/livedriver ./tests/livedriver"'
)


def _dotnet_option_variables(environ: Mapping[str, str]) -> list[str]:
    """The refused .NET host variables present in ``environ`` (names only, never values): the
    names of ``DOTNET_OPTION_VARIABLES`` in that order, then the prefixed names, sorted."""
    named = [name for name in DOTNET_OPTION_VARIABLES if name in environ]
    prefixed = sorted(
        name for name in environ if name not in named and name.startswith(DOTNET_OPTION_PREFIXES)
    )
    return [*named, *prefixed]


Factory = Callable[[TradeSmart, Mapping[str, str]], SdkUnderTest]


def dist_refusal(js_root: Path = JS_ROOT) -> str | None:
    """Why the built SDK cannot be used, or ``None``: ``dist/index.js`` missing, any file under
    ``src/`` newer than it (the build is older than the sources: it would test other code), or a
    file that cannot be examined (an ``OSError`` is a refusal, never a traceback)."""
    built = js_root / "dist" / "index.js"
    try:
        built_exists = built.is_file()
    except OSError as exc:
        return (
            f"a file of the JavaScript SDK cannot be examined ({type(exc).__name__}); the build "
            f"under {js_root} cannot be checked against src/"
        )
    if not built_exists:
        return (
            f"the JavaScript SDK is not built ({built} is missing); run `docker compose run --rm "
            "dev npm run build` from sdk-javascript/, then start the matrix again"
        )
    newest: tuple[int, Path] | None = None
    try:
        built_at = built.stat().st_mtime_ns
        for source in (js_root / "src").rglob("*"):
            if source.is_file():
                changed = source.stat().st_mtime_ns
                if changed > built_at and (newest is None or changed > newest[0]):
                    newest = (changed, source)
    except OSError as exc:
        return (
            f"a file of the JavaScript SDK cannot be examined ({type(exc).__name__}); the build "
            f"under {js_root} cannot be checked against src/"
        )
    if newest is None:
        return None
    return (
        f"the JavaScript build ({built}) is older than src/ ({newest[1].relative_to(js_root)} "
        "changed after it): run `docker compose run --rm dev npm run build` from "
        "sdk-javascript/, then start the matrix again"
    )


def build_javascript(
    client: TradeSmart,
    environ: Mapping[str, str],
    *,
    js_root: Path = JS_ROOT,
    results_root: Path | None = None,
) -> SdkUnderTest:
    """The JavaScript SDK under test: a ``DriverSdk`` on the driver program (see the module
    docstring). Refuses (``Refusal``) before any process starts when the build is stale."""
    reason = dist_refusal(js_root)
    if reason is not None:
        raise Refusal(f"{reason}; refusing")
    return _driver_sdk(list(JS_COMMAND), JS_NAME, client, environ, results_root)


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


def _classpath_entries(text: str) -> list[str]:
    """The entries of a classpath file (separated by the platform's ``os.pathsep``, the separator
    Maven wrote it with on this machine; blanks dropped)."""
    return [entry.strip() for entry in text.split(os.pathsep) if entry.strip()]


def _java_folders(java_root: Path) -> list[Path]:
    """The class folders on the driver's classpath: the SDK's classes, then the driver's own."""
    return [java_root / JAVA_SDK_CLASSES, java_root / JAVA_DRIVER_CLASSES]


def java_build_refusal(java_root: Path = JAVA_ROOT) -> str | None:
    """Why the Java driver build cannot be used, or ``None``:

    - the driver class (``target/driver-classes/...Driver.class``), the classpath file
      (``target/driver.classpath``) or ``pom.xml`` missing;
    - the classpath file without entries, or an entry that is not the absolute path of an
      existing file (an empty Maven cache, a folder);
    - a class folder or a jar of the driver's classpath holding the SDK tests' resolver service
      file (``META-INF/services/java.net.spi.InetAddressResolverProvider``: the network guard of
      the tests, which would block every request), or a jar that cannot be read as one;
    - any file under ``src/``, or ``pom.xml``, newer than the older of the driver class and the
      classpath file (the build is older than the sources: it would test other code);
    - a file that cannot be examined (``OSError``, or a classpath file that is not UTF-8 text:
      a refusal, never a traceback).

    Every reason names the command to run (from ``sdk-java/``)."""
    built = java_root / JAVA_DRIVER_CLASS_FILE
    classpath = java_root / JAVA_CLASSPATH_FILE
    pom = java_root / "pom.xml"
    how = f"run `{JAVA_BUILD_COMMAND}` from sdk-java/, then start the matrix again"
    deps = (
        f"run `{JAVA_DEPS_COMMAND}` and then `{JAVA_BUILD_COMMAND}` from sdk-java/, then start "
        "the matrix again"
    )
    try:
        for needed in (built, classpath, pom):
            if not needed.is_file():
                return f"the Java driver is not built ({needed} is missing); {how}"
        entries = _classpath_entries(classpath.read_text(encoding="utf-8"))
        if not entries:
            return f"the Java driver's classpath file ({classpath}) names no dependency; {deps}"
        for entry in entries:
            if not Path(entry).is_absolute() or not Path(entry).is_file():
                return (
                    f"the Java driver's classpath file ({classpath}) names {entry}, which is not "
                    f"the absolute path of an existing file (is the Maven cache empty?); {deps}"
                )
        guard = (
            f"{JAVA_RESOLVER_SERVICE.as_posix()} (the SDK tests' network guard, which would "
            f"block every request of the driver); {how}"
        )
        for folder in _java_folders(java_root):
            if (folder / JAVA_RESOLVER_SERVICE).exists():
                return f"{folder} holds {guard}"
        for entry in entries:
            try:
                with zipfile.ZipFile(entry) as jar:
                    held = JAVA_RESOLVER_SERVICE.as_posix() in jar.namelist()
            except zipfile.BadZipFile as exc:
                return (
                    f"the Java driver's classpath file names {entry}, which cannot be read as a "
                    f"jar ({type(exc).__name__}); {deps}"
                )
            if held:
                return f"the jar {entry} on the Java driver's classpath holds {guard}"
        built_at = min(built.stat().st_mtime_ns, classpath.stat().st_mtime_ns)
        newest: tuple[int, Path] | None = None
        for source in [pom, *(java_root / "src").rglob("*")]:
            if source.is_file():
                changed = source.stat().st_mtime_ns
                if changed > built_at and (newest is None or changed > newest[0]):
                    newest = (changed, source)
    except (OSError, ValueError) as exc:  # ValueError: a classpath file that is not UTF-8 text
        return (
            f"a file of the Java SDK cannot be examined ({type(exc).__name__}); the driver build "
            f"under {java_root} cannot be checked against src/ and pom.xml; {how}"
        )
    if newest is None:
        return None
    changed = newest[1].relative_to(java_root).as_posix()
    return (
        f"the Java driver build ({built}, {classpath.name}) is older than its sources "
        f"({changed} changed after it): {how}"
    )


def java_command(java_root: Path = JAVA_ROOT, results_root: Path | None = None) -> list[str]:
    """``java -Xlog:disable -Xlog:all=warning:stderr -XX:+DisplayVMOutputToStderr
    -XX:ErrorFile=<results>/driver-stderr/hs_err_%p.log -cp <target/classes:target/driver-classes:
    the classpath file's entries> in.tradesmartonline.sdk.liveorders.Driver`` (``:`` standing for
    the platform's ``os.pathsep``, ``;`` on Windows). The classpath file is Maven's
    ``dependency:build-classpath`` output (runtime scope), written in the Linux ``sdk-java``
    container (entries joined by that machine's path separator, ``:``; jars in the Maven cache at
    ``/root/.m2``, which the live-testing image mounts read-only at the same path); it is read
    with this machine's ``os.pathsep``, the build and the harness running on the same kind of
    machine. The log flags keep every
    JVM log line and the VM's console output off stdout, the protocol channel; a crash report
    goes under ``results_root`` (``RESULTS_ROOT`` when ``None``)."""
    entries = _classpath_entries((java_root / JAVA_CLASSPATH_FILE).read_text(encoding="utf-8"))
    classpath = [*(str(folder) for folder in _java_folders(java_root)), *entries]
    root = results_root if results_root is not None else RESULTS_ROOT
    return [
        "java",
        *JAVA_LOG_FLAGS,
        f"-XX:ErrorFile={root / JAVA_ERROR_FILE}",
        "-cp",
        os.pathsep.join(classpath),
        JAVA_DRIVER_CLASS,
    ]


def build_java(
    client: TradeSmart,
    environ: Mapping[str, str],
    *,
    java_root: Path = JAVA_ROOT,
    results_root: Path | None = None,
) -> SdkUnderTest:
    """The Java SDK under test: a ``DriverSdk`` on the driver class, built and started as for
    JavaScript (see the module docstring). Refuses (``Refusal``) before any process starts when
    the driver build is missing, stale or unsafe (``java_build_refusal``), or when the environment
    it would pass to the driver holds a JVM options variable (``JAVA_OPTION_VARIABLES``: the JVM
    reads them, and they can put output on stdout, the protocol channel)."""
    for variable in JAVA_OPTION_VARIABLES:
        if variable in environ:
            raise Refusal(
                f"{variable} is set; the Java driver never runs with a JVM options variable (it "
                "could put JVM output on stdout, the protocol): unset it in the shell that starts "
                "the matrix; refusing"
            )
    reason = java_build_refusal(java_root)
    if reason is not None:
        raise Refusal(f"{reason}; refusing")
    try:
        command = java_command(java_root, results_root)
    except (OSError, ValueError) as exc:
        raise Refusal(
            f"the Java driver's classpath file cannot be read ({type(exc).__name__}); refusing"
        ) from exc
    # The crash report's folder exists before the JVM starts (else HotSpot writes the report into
    # the working directory); best effort, as the stderr log's own folder.
    root = results_root if results_root is not None else RESULTS_ROOT
    with contextlib.suppress(OSError):
        (root / JAVA_ERROR_FILE).parent.mkdir(parents=True, exist_ok=True)
    return _driver_sdk(command, JAVA_NAME, client, environ, results_root)


def dotnet_build_refusal(dotnet_root: Path = DOTNET_ROOT) -> str | None:
    """Why the .NET driver build cannot be used, or ``None``:

    - the driver dll (``tests/TradeSmart.LiveDriver/bin/Release/net10.0/TradeSmart.LiveDriver.dll``)
      or a root build file (``DOTNET_BUILD_FILES``: ``Directory.Build.props``,
      ``Directory.Packages.props``, ``global.json``) missing;
    - any file under ``src/`` or ``tests/TradeSmart.LiveDriver/``, or a root build file, newer than
      the dll (the build is older than the sources: it would test other code); files in ``bin/``
      and ``obj/`` folders are build outputs and never count;
    - a file that cannot be examined (an ``OSError`` is a refusal, never a traceback).

    Every reason names the build command (from ``sdk-dotnet/``)."""
    built = dotnet_root / DOTNET_DRIVER_DLL
    build_files = [dotnet_root / name for name in DOTNET_BUILD_FILES]
    how = f"run `{DOTNET_BUILD_COMMAND}` from sdk-dotnet/, then start the matrix again"
    newest: tuple[int, Path] | None = None
    try:
        for needed in (built, *build_files):
            if not needed.is_file():
                return f"the .NET driver is not built ({needed} is missing); {how}"
        built_at = built.stat().st_mtime_ns
        sources = [
            source
            for folder in DOTNET_SOURCES
            for source in (dotnet_root / folder).rglob("*")
            if not DOTNET_OUTPUT_FOLDERS.intersection(source.relative_to(dotnet_root).parts[:-1])
        ]
        for source in [*build_files, *sources]:
            if source.is_file():
                changed = source.stat().st_mtime_ns
                if changed > built_at and (newest is None or changed > newest[0]):
                    newest = (changed, source)
    except OSError as exc:
        return (
            f"a file of the .NET SDK cannot be examined ({type(exc).__name__}); the driver build "
            f"under {dotnet_root} cannot be checked against src/, "
            f"{DOTNET_DRIVER_PROJECT.as_posix()}/ and the root build files; {how}"
        )
    if newest is None:
        return None
    changed = newest[1].relative_to(dotnet_root).as_posix()
    return (
        f"the .NET driver build ({built}) is older than its sources ({changed} changed after "
        f"it): {how}"
    )


def build_dotnet(
    client: TradeSmart,
    environ: Mapping[str, str],
    *,
    dotnet_root: Path = DOTNET_ROOT,
    results_root: Path | None = None,
) -> SdkUnderTest:
    """The .NET SDK under test: a ``DriverSdk`` on ``dotnet <the driver dll>``, started as for
    JavaScript (see the module docstring). Refuses (``Refusal``) before any process starts when
    the environment it would pass to the driver holds a .NET host variable that loads foreign code
    or redirects the host's output (``DOTNET_OPTION_VARIABLES``, ``DOTNET_OPTION_PREFIXES``: such
    code or output could reach stdout, the protocol channel), or when the driver build is missing
    or stale (``dotnet_build_refusal``)."""
    found = _dotnet_option_variables(environ)
    if found:
        raise Refusal(
            f"{found[0]} is set; the .NET driver never runs with it (it loads foreign code into "
            "the driver or redirects the host's output, which could write to stdout, the "
            "protocol): unset it in the shell that starts the matrix; refusing"
        )
    reason = dotnet_build_refusal(dotnet_root)
    if reason is not None:
        raise Refusal(f"{reason}; refusing")
    command = ["dotnet", str(dotnet_root / DOTNET_DRIVER_DLL)]
    return _driver_sdk(command, DOTNET_NAME, client, environ, results_root)


def go_build_refusal(go_root: Path = GO_ROOT) -> str | None:
    """Why the Go driver binary cannot be used, or ``None``:

    - the binary (``bin/livedriver``) missing (or not a file), or not executable;
    - any ``*.go`` file, ``go.mod`` or ``go.sum`` under ``sdk-go/`` outside ``bin/`` newer than
      the binary (the build is older than the sources: it would test other code);
    - a file that cannot be examined (an ``OSError`` is a refusal, never a traceback).

    Every reason names the build command (from ``sdk-go/``)."""
    built = go_root / GO_DRIVER_BINARY
    how = f"run `{GO_BUILD_COMMAND}` from sdk-go/, then start the matrix again"
    newest: tuple[int, Path] | None = None
    try:
        if not built.is_file():
            return f"the Go driver is not built ({built} is missing); {how}"
        if not os.access(built, os.X_OK):
            return f"the Go driver binary ({built}) is not executable; {how}"
        built_at = built.stat().st_mtime_ns
        for source in go_root.rglob("*"):
            relative = source.relative_to(go_root)
            if relative.parts[0] == GO_OUTPUT_FOLDER:
                continue
            if source.name not in GO_SOURCE_NAMES and source.suffix != GO_SOURCE_SUFFIX:
                continue
            if source.is_file():
                changed = source.stat().st_mtime_ns
                if changed > built_at and (newest is None or changed > newest[0]):
                    newest = (changed, source)
    except OSError as exc:
        return (
            f"a file of the Go SDK cannot be examined ({type(exc).__name__}); the driver build "
            f"under {go_root} cannot be checked against its sources; {how}"
        )
    if newest is None:
        return None
    changed = newest[1].relative_to(go_root).as_posix()
    return (
        f"the Go driver build ({built}) is older than its sources ({changed} changed after it): "
        f"{how}"
    )


def build_go(
    client: TradeSmart,
    environ: Mapping[str, str],
    *,
    go_root: Path = GO_ROOT,
    results_root: Path | None = None,
) -> SdkUnderTest:
    """The Go SDK under test: a ``DriverSdk`` on the static driver binary, started as for
    JavaScript (see the module docstring). Refuses (``Refusal``) before any process starts when
    the binary is missing or stale (``go_build_refusal``)."""
    reason = go_build_refusal(go_root)
    if reason is not None:
        raise Refusal(f"{reason}; refusing")
    return _driver_sdk([str(go_root / GO_DRIVER_BINARY)], GO_NAME, client, environ, results_root)


def _python(client: TradeSmart, environ: Mapping[str, str]) -> SdkUnderTest:
    return PythonSdk(client)


def _javascript(client: TradeSmart, environ: Mapping[str, str]) -> SdkUnderTest:
    return build_javascript(client, environ, js_root=JS_ROOT)


def _java(client: TradeSmart, environ: Mapping[str, str]) -> SdkUnderTest:
    return build_java(client, environ, java_root=JAVA_ROOT)


def _dotnet(client: TradeSmart, environ: Mapping[str, str]) -> SdkUnderTest:
    return build_dotnet(client, environ, dotnet_root=DOTNET_ROOT)


def _go(client: TradeSmart, environ: Mapping[str, str]) -> SdkUnderTest:
    return build_go(client, environ, go_root=GO_ROOT)


# One ordered registry; the order is the order of ``all``.
REGISTRY: dict[str, Factory] = {
    DEFAULT: _python,
    JS_NAME: _javascript,
    JAVA_NAME: _java,
    DOTNET_NAME: _dotnet,
    GO_NAME: _go,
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
