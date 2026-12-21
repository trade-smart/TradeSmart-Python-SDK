"""The store of built live-order drivers: one folder per build, labelled with a fingerprint of the
source it was built from.

``<repository>/.live-drivers/<sdk>/<first 16 characters of the fingerprint>/`` (git-ignored) holds

- ``files/``: the driver and everything it needs beside the live-testing image's runtimes;
- ``manifest.json``: the full fingerprint, the inputs, the SHA-256 of every stored file, the
  toolchain the build printed and the time.

The fingerprint is a SHA-256 over every file of the SDK's folder, by path and content, except what
the driver build never reads (``SPECS``), plus the SDK's build steps (``driver_builds/<sdk>.sh``).
A file nobody listed counts, so a new build file is covered by default; ``Dockerfile`` and
``compose.yaml`` are files of the folder, so the declared toolchain counts too. File times never
count in it: switching a branch and back gives the same fingerprint.

``lookup`` returns the stored build of the source as it is now, or refuses (``StoreError``). A build
is made in three steps (the maintainers' ``build-drivers.ps1`` runs them): ``begin``, the build
steps in the SDK's own Docker service, ``finish``. ``finish`` takes the fingerprint again
and compares each input's file time and size with those at ``begin`` (the one use of file times), so
an edit during the build, even one put back, stores nothing. Run from ``sdk-python/``::

    python -m tests.live_orders.uat_matrix.driver_store begin|finish|check <sdk> [--force]

Only the standard library is used, and nothing here starts a driver.
"""

from __future__ import annotations

import argparse
import contextlib
import hashlib
import json
import os
import shutil
import sys
import time
from collections.abc import Iterator, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

REPO = Path(__file__).resolve().parents[4]
STORE_ROOT = REPO / ".live-drivers"
STEPS_ROOT = Path(__file__).resolve().parent / "driver_builds"
STAGING = ".staging"
FILES = "files"
MANIFEST = "manifest.json"
BEGIN = "begin.json"
TOOLCHAIN = "toolchain.txt"
# Changes when the meaning of a stored build changes: every older build is then refused.
FORMAT = 1
LABEL_LENGTH = 16
# How many builds of one SDK stay in the store.
KEEP = 3
# The steps file's name among the inputs (no file of an SDK's folder can have it).
STEPS_INPUT = "<build steps>"


class StoreError(Exception):
    """No stored build can be used, or a build cannot be stored; the text is the reason."""


@dataclass(frozen=True)
class Spec:
    """How one SDK's driver is fingerprinted and stored. Paths are relative to the SDK's folder,
    with ``/``; an entry covers the file or the whole folder of that name."""

    folder: str
    # Never read by the driver build.
    unread: tuple[str, ...]
    # What the build must leave in ``files/``.
    needed: tuple[str, ...]
    # Parts of ``unread`` the build does read.
    read: tuple[str, ...] = ()
    # Build output folders, at any depth.
    outputs: frozenset[str] = frozenset()
    # Name starts of other build output folders, directly in the SDK's folder.
    output_starts: tuple[str, ...] = ()
    # File name endings never read by the driver build.
    unread_endings: tuple[str, ...] = ()


_COMMON = (
    ".gitignore",
    ".live-results",
    "CHANGELOG.md",
    "CONTRIBUTING.md",
    "LICENSE",
    "NOTICE",
    "README.md",
    "docs",
    "repo-root",
)

SPECS: dict[str, Spec] = {
    "javascript": Spec(
        folder="sdk-javascript",
        unread=(
            *_COMMON,
            ".prettierignore",
            ".prettierrc.json",
            "coverage",
            "dist",
            "eslint.config.js",
            "examples",
            "node_modules",
            "tests",
            "vitest.config.ts",
        ),
        read=("tests/helpers/offline-driver.ts", "tests/live_orders/driver.ts"),
        output_starts=("dist.tmp-",),  # made and removed by its test run
        needed=(
            "dist/index.js",
            "node_modules/decimal.js/package.json",
            "node_modules/undici/package.json",
            "package.json",
            "tests/helpers/offline-driver.ts",
            "tests/live_orders/driver.ts",
        ),
    ),
    "java": Spec(
        folder="sdk-java",
        unread=(*_COMMON, "examples", "src/test", "target"),
        read=("src/test/java/in/tradesmartonline/sdk/liveorders",),
        needed=(
            "classes/module-info.class",
            "driver-classes/in/tradesmartonline/sdk/liveorders/Driver.class",
            "driver-classes/in/tradesmartonline/sdk/liveorders/DriverOffline.class",
        ),
    ),
    "dotnet": Spec(
        folder="sdk-dotnet",
        unread=(
            *_COMMON,
            "artifacts",
            "examples",
            "tests/TradeSmart.AotSmoke",
            "tests/TradeSmart.LiveTests",
            "tests/TradeSmart.Tests",
        ),
        outputs=frozenset({"bin", "obj", "TestResults"}),
        needed=(
            "driver/TradeSmart.LiveDriver.dll",
            "driver/TradeSmart.LiveDriver.runtimeconfig.json",
            "driver/TradeSmart.dll",
            "offline/TradeSmart.LiveDriver.Offline.dll",
        ),
    ),
    "go": Spec(
        folder="sdk-go",
        unread=(*_COMMON, "api", "bin", "coverage.out", "examples", "tests/live"),
        unread_endings=("_test.go", ".test"),
        needed=("livedriver", "livedriver-offline"),
    ),
    "rust": Spec(
        folder="sdk-rust",
        unread=(*_COMMON, "api", "bench-baseline", "bin", "coverage", "target"),
        needed=("livedriver", "livedriver-offline"),
    ),
}


def build_command(name: str) -> str:
    """What to run when a build is missing, as every refusal says it."""
    return f"run the maintainers' `build-drivers.ps1 -Sdk {name}`, then start the matrix again"


def _covers(entries: Sequence[str], path: str) -> bool:
    return any(path == entry or path.startswith(f"{entry}/") for entry in entries)


def _holds(folder: str, entries: Sequence[str]) -> bool:
    """Whether one of ``entries`` lies below ``folder``."""
    return any(entry.startswith(f"{folder}/") for entry in entries)


def _raise(error: OSError) -> None:
    raise error


def _sha256(path: Path) -> str:
    with path.open("rb") as file:
        return hashlib.file_digest(file, "sha256").hexdigest()


def _input_paths(spec: Spec, root: Path) -> Iterator[str]:
    for current, folders, names in os.walk(root, onerror=_raise):
        here = Path(current).relative_to(root).as_posix()
        prefix = "" if here == "." else f"{here}/"
        visit = []
        for folder in folders:
            path = prefix + folder
            if folder in spec.outputs or path.startswith(spec.output_starts or "\0"):
                continue
            if _covers(spec.unread, path) and not (
                _covers(spec.read, path) or _holds(path, spec.read)
            ):
                continue
            if Path(current, folder).is_symlink():  # os.walk would leave it out without a word
                raise StoreError(f"{path} is a linked folder, which is never followed")
            visit.append(folder)
        folders[:] = visit
        for name in names:
            path = prefix + name
            skipped = _covers(spec.unread, path) or name.endswith(spec.unread_endings or "\0")
            if _covers(spec.read, path) or not skipped:
                yield path


def inputs(name: str, sdk_root: Path, steps_root: Path = STEPS_ROOT) -> dict[str, str]:
    """Every input of the SDK's driver build and the SHA-256 of its content, sorted by path.
    ``StoreError`` when a file cannot be read (never a partial list)."""
    spec = SPECS[name]
    try:
        found = {path: _sha256(sdk_root / path) for path in sorted(_input_paths(spec, sdk_root))}
        found[STEPS_INPUT] = _sha256(steps_root / f"{name}.sh")
    except OSError as exc:
        raise StoreError(
            f"a source file of the {name} driver cannot be examined ({type(exc).__name__})"
        ) from exc
    return found


def _stamps(name: str, sdk_root: Path, steps_root: Path) -> dict[str, str]:
    """The file time and size of every input: a file written to during a build differs."""
    spec = SPECS[name]
    try:
        paths = {path: sdk_root / path for path in _input_paths(spec, sdk_root)}
        paths[STEPS_INPUT] = steps_root / f"{name}.sh"
        stats = {path: file.stat() for path, file in sorted(paths.items())}
    except OSError as exc:
        raise StoreError(
            f"a source file of the {name} driver cannot be examined ({type(exc).__name__})"
        ) from exc
    return {path: f"{stat.st_mtime_ns} {stat.st_size}" for path, stat in stats.items()}


def fingerprint(name: str, found: Mapping[str, str]) -> str:
    """The fingerprint of these inputs (``inputs``)."""
    digest = hashlib.sha256(f"{FORMAT}\n{name}\n".encode())
    for path, content in sorted(found.items()):
        digest.update(f"{path}\0{content}\n".encode("utf-8", "surrogateescape"))
    return digest.hexdigest()


def _changes(before: Mapping[str, str], after: Mapping[str, str]) -> str:
    """The inputs that differ, at most three of them named."""
    changed = sorted(p for p in {*before, *after} if before.get(p) != after.get(p))
    more = f" and {len(changed) - 3} more" if len(changed) > 3 else ""
    return ", ".join(changed[:3]) + more


def _read_manifest(folder: Path) -> dict[str, Any] | None:
    """The folder's manifest, or ``None`` when it has none that can be used."""
    try:
        data = json.loads((folder / MANIFEST).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if (
        not isinstance(data, dict)
        or data.get("format") != FORMAT
        or not all(isinstance(data.get(key), str) for key in ("sdk", "fingerprint", "created"))
        or not all(isinstance(data.get(key), dict) for key in ("inputs", "files"))
    ):
        return None
    return data


def _stored(name: str, store_root: Path) -> list[tuple[Path, dict[str, Any]]]:
    """The SDK's usable builds, the newest first."""
    folder = store_root / name
    if not folder.is_dir():
        return []
    found = [(entry, _read_manifest(entry)) for entry in folder.iterdir() if entry.is_dir()]
    usable = [(entry, manifest) for entry, manifest in found if manifest is not None]
    return sorted(usable, key=lambda item: item[1]["created"], reverse=True)


def _content(files: Path) -> dict[str, str]:
    """Every stored file and its SHA-256. A link is refused: its target is not in the store."""
    found: dict[str, str] = {}
    for current, folders, names in os.walk(files, onerror=_raise):
        for entry in (*folders, *names):
            if Path(current, entry).is_symlink():
                raise StoreError(f"{entry} is a link, which a stored build never holds")
        for item in names:
            path = Path(current, item)
            found[path.relative_to(files).as_posix()] = _sha256(path)
    return dict(sorted(found.items()))


def lookup(
    name: str,
    sdk_root: Path | None = None,
    store_root: Path | None = None,
    steps_root: Path = STEPS_ROOT,
) -> Path:
    """The ``files`` folder of the stored build made from the source as it is now. ``StoreError``
    (naming the build command) when there is none, or when a stored file is not the one built."""
    root = sdk_root if sdk_root is not None else REPO / SPECS[name].folder
    store = store_root if store_root is not None else STORE_ROOT
    how = build_command(name)
    try:
        now = inputs(name, root, steps_root)
        wanted = fingerprint(name, now)
        builds = _stored(name, store)
        folder = store / name / wanted[:LABEL_LENGTH]
        manifest = next((data for entry, data in builds if entry == folder), None)
        if manifest is None or manifest["sdk"] != name or manifest["fingerprint"] != wanted:
            if not builds:
                raise StoreError(f"the {name} driver is not built ({store / name} holds no build)")
            raise StoreError(
                f"the {name} driver is not built from this source (fingerprint "
                f"{wanted[:LABEL_LENGTH]}); different from the newest stored build: "
                f"{_changes(builds[0][1]['inputs'], now) or 'its label'}"
            )
        held = _content(folder / FILES)
        if held != manifest["files"]:
            raise StoreError(
                f"the stored {name} driver ({folder}) is not as it was built: "
                f"{_changes(manifest['files'], held)}"
            )
    except StoreError as exc:
        raise StoreError(f"{exc}; {how}") from exc
    except OSError as exc:
        raise StoreError(
            f"the stored {name} driver cannot be examined ({type(exc).__name__}); {how}"
        ) from exc
    return folder / FILES


def begin(
    name: str,
    sdk_root: Path | None = None,
    store_root: Path | None = None,
    steps_root: Path = STEPS_ROOT,
    *,
    force: bool = False,
) -> Path | None:
    """Start a build: an empty staging ``files`` folder for the build steps, or ``None`` when the
    source's build is stored and intact (and not ``force``)."""
    root = sdk_root if sdk_root is not None else REPO / SPECS[name].folder
    store = store_root if store_root is not None else STORE_ROOT
    if not force:
        with contextlib.suppress(StoreError):
            lookup(name, root, store, steps_root)
            return None
    stamps = _stamps(name, root, steps_root)  # before the content: a later edit always shows
    found = inputs(name, root, steps_root)
    staging = store / STAGING / name
    if staging.exists():
        shutil.rmtree(staging)
    (staging / FILES).mkdir(parents=True)
    (staging / BEGIN).write_text(json.dumps({"inputs": found, "stamps": stamps}), encoding="utf-8")
    return staging / FILES


def finish(
    name: str,
    sdk_root: Path | None = None,
    store_root: Path | None = None,
    steps_root: Path = STEPS_ROOT,
) -> Path:
    """Store what the build steps left in the staging folder, and return the stored build's folder.
    ``StoreError`` (and no stored build) when the source changed since ``begin`` or the build left
    out a file the driver needs."""
    root = sdk_root if sdk_root is not None else REPO / SPECS[name].folder
    store = store_root if store_root is not None else STORE_ROOT
    staging = store / STAGING / name
    try:
        before: dict[str, dict[str, str]] = json.loads(
            (staging / BEGIN).read_text(encoding="utf-8")
        )
    except (OSError, ValueError) as exc:
        raise StoreError(f"no {name} driver build was begun") from exc
    now = inputs(name, root, steps_root)
    stamps = _stamps(name, root, steps_root)
    if now != before["inputs"] or stamps != before["stamps"]:
        shutil.rmtree(staging)
        raise StoreError(
            f"the source changed while the {name} driver was built "
            f"({_changes(before['stamps'], stamps)}); nothing is stored; build it again"
        )
    for needed in SPECS[name].needed:
        path = staging / FILES / needed
        if not path.is_file() or path.stat().st_size == 0:
            raise StoreError(f"the {name} driver build left no {needed}; nothing is stored")
    toolchain = staging / TOOLCHAIN
    wanted = fingerprint(name, now)
    manifest = {
        "format": FORMAT,
        "sdk": name,
        "fingerprint": wanted,
        "created": datetime.now(UTC).isoformat(timespec="microseconds"),
        "toolchain": toolchain.read_text(encoding="utf-8").split("\n")
        if toolchain.exists()
        else [],
        "inputs": now,
        "files": _content(staging / FILES),
    }
    (staging / MANIFEST).write_text(json.dumps(manifest, indent=1), encoding="utf-8")
    (staging / BEGIN).unlink()
    toolchain.unlink(missing_ok=True)
    folder = store / name / wanted[:LABEL_LENGTH]
    folder.parent.mkdir(parents=True, exist_ok=True)
    if folder.exists():
        shutil.rmtree(folder)
    _rename(staging, folder)
    _prune(name, store)
    return folder


def _rename(staging: Path, folder: Path) -> None:
    """Rename, trying again for a while: on Windows a virus scanner can hold a new file open."""
    for _ in range(9):
        with contextlib.suppress(PermissionError):
            staging.rename(folder)
            return
        time.sleep(1)
    staging.rename(folder)


def _prune(name: str, store: Path) -> None:
    """Keep the newest ``KEEP`` builds of the SDK; a folder without a usable manifest goes too."""
    kept = {entry for entry, _ in _stored(name, store)[:KEEP]}
    for entry in (store / name).iterdir():
        if entry not in kept and entry.is_dir() and not entry.is_symlink():
            shutil.rmtree(entry)


def main(argv: Sequence[str] | None = None) -> int:
    """``begin`` prints ``build`` or ``current``; ``check`` exits 1 when a build is needed."""
    parser = argparse.ArgumentParser(prog="driver_store")
    parser.add_argument("action", choices=("begin", "finish", "check"))
    parser.add_argument("sdk", choices=tuple(SPECS))
    parser.add_argument("--force", action="store_true", help="begin: build even when stored")
    options = parser.parse_args(argv)
    name: str = options.sdk
    out = sys.stdout
    try:
        if options.action == "begin":
            staged = begin(name, force=options.force)
            out.write("current\n" if staged is None else "build\n")
        elif options.action == "finish":
            out.write(f"stored {name} {finish(name).name}\n")
        else:
            out.write(f"current {name} {lookup(name).parent.name}\n")
    except StoreError as exc:
        sys.stderr.write(f"{exc}\n")
        return 1
    except OSError as exc:
        sys.stderr.write(f"the {name} driver store cannot be read or written: {exc!r}\n")
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
