"""``driver_store``: the fingerprint of a driver's source, the store, and the refusals. Offline: no
build runs, no driver starts; the SDK folders here are small stand-ins."""

from __future__ import annotations

import json
import os
import shutil
from pathlib import Path

import pytest

from tests.live_orders.uat_matrix import driver_store as store

REPO = Path(__file__).resolve().parents[3]
SDKS = ["javascript", "java", "dotnet", "go", "rust"]

# For each SDK: files the driver build reads (source, build settings, dependencies, toolchain) and
# files it does not.
READ = {
    "javascript": [
        "src/index.ts",
        "package.json",
        "package-lock.json",
        "tsconfig.json",
        "tsconfig.build.json",
        "scripts/finish-bin.mjs",
        "tests/live_orders/driver.ts",
        "tests/helpers/offline-driver.ts",
        "Dockerfile",
        "compose.yaml",
    ],
    "java": [
        "src/main/java/A.java",
        "src/main/resources/a.txt",
        "src/test/java/in/tradesmartonline/sdk/liveorders/Driver.java",
        "pom.xml",
        ".mvn/maven.config",
        "mvnw",
        "Dockerfile",
        "compose.yaml",
    ],
    "dotnet": [
        "src/TradeSmart/A.cs",
        "src/TradeSmart/packages.lock.json",
        "tests/TradeSmart.LiveDriver/Program.cs",
        "tests/TradeSmart.LiveDriver.Offline/Program.cs",
        "Directory.Build.props",
        "Directory.Packages.props",
        "global.json",
        "nuget.config",
        ".editorconfig",
        "Dockerfile",
        "compose.yaml",
    ],
    "go": [
        "client.go",
        "go.mod",
        "go.sum",
        "greeks/greeks.go",
        "tests/livedriver/main.go",
        "tests/livedriver/offline/main.go",
        "embedded.txt",
        "Dockerfile",
        "compose.yaml",
    ],
    "rust": [
        "tradesmart/src/lib.rs",
        "tradesmart/build-data.txt",
        "livedriver/src/main.rs",
        "Cargo.toml",
        "Cargo.lock",
        "examples/Cargo.toml",
        "scripts/build-livedriver.sh",
        "Dockerfile",
        "compose.yaml",
    ],
}
UNREAD = {
    "javascript": ["README.md", "docs/a.md", "dist/index.js", "node_modules/x/a.js",
                   "tests/unit/a.test.ts", "tests/helpers/other.ts"],
    "java": ["README.md", "docs/a.md", "target/classes/A.class", "examples/A.java",
             "src/test/java/in/tradesmartonline/sdk/ATest.java"],
    "dotnet": ["README.md", "docs/a.md", "src/TradeSmart/bin/a.dll", "src/TradeSmart/obj/a.json",
               "tests/TradeSmart.LiveDriver/obj/b.json", "tests/TradeSmart.Tests/A.cs"],
    "go": ["README.md", "docs/a.md", "bin/livedriver", "client_test.go", "coverage.out",
           "tests/live/a.go"],
    "rust": ["README.md", "docs/a.md", "target/a.o", "bin/livedriver", "api/tradesmart.txt"],
}  # fmt: skip


class Tree:
    """A stand-in SDK folder, its build steps and an empty store."""

    def __init__(self, base: Path, name: str) -> None:
        self.name = name
        self.root = base / store.SPECS[name].folder
        self.store = base / "store"
        self.steps = base / "steps"
        self.write(*READ[name], *UNREAD[name])
        self.steps.mkdir()
        (self.steps / f"{name}.sh").write_text("build\n", encoding="utf-8")

    def write(self, *paths: str, text: str = "one\n") -> None:
        for path in paths:
            target = self.root / path
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(text, encoding="utf-8")

    def begin(self, *, force: bool = False) -> Path | None:
        return store.begin(self.name, self.root, self.store, self.steps, force=force)

    def finish(self) -> Path:
        return store.finish(self.name, self.root, self.store, self.steps)

    def lookup(self) -> Path:
        return store.lookup(self.name, self.root, self.store, self.steps)

    def label(self) -> str:
        found = store.inputs(self.name, self.root, self.steps)
        return store.fingerprint(self.name, found)

    def build(self, text: str = "built\n") -> Path:
        files = self.begin(force=True)
        assert files is not None
        for needed in store.SPECS[self.name].needed:
            (files / needed).parent.mkdir(parents=True, exist_ok=True)
            (files / needed).write_text(text, encoding="utf-8")
        return self.finish()

    def refused(self) -> str:
        with pytest.raises(store.StoreError) as caught:
            self.lookup()
        return str(caught.value)


@pytest.fixture(params=SDKS)
def tree(request: pytest.FixtureRequest, tmp_path: Path) -> Tree:
    return Tree(tmp_path, request.param)


@pytest.fixture
def go(tmp_path: Path) -> Tree:
    return Tree(tmp_path, "go")


# -- the fingerprint ------------------------------------------------------------------------------


@pytest.mark.parametrize(("name", "path"), [(name, path) for name in SDKS for path in READ[name]])
def test_a_change_to_any_input_refuses_the_stored_driver(
    tmp_path: Path, name: str, path: str
) -> None:
    tree = Tree(tmp_path, name)
    tree.build()
    tree.lookup()
    tree.write(path, text="two\n")
    reason = tree.refused()
    assert path in reason and f"build-drivers.ps1 -Sdk {name}" in reason
    tree.write(path, text="one\n")  # the content is back: so is the driver, without a build
    tree.lookup()


@pytest.mark.parametrize(("name", "path"), [(name, path) for name in SDKS for path in UNREAD[name]])
def test_a_file_the_build_never_reads_does_not_count(tmp_path: Path, name: str, path: str) -> None:
    tree = Tree(tmp_path, name)
    tree.build()
    tree.write(path, text="two\n")
    tree.lookup()


def test_the_build_steps_count(tree: Tree) -> None:
    tree.build()
    (tree.steps / f"{tree.name}.sh").write_text("build otherwise\n", encoding="utf-8")
    assert store.STEPS_INPUT in tree.refused()


def test_a_new_a_removed_and_a_renamed_input_count(tree: Tree) -> None:
    tree.build()
    tree.write("a-file-nobody-listed.cfg")
    assert "a-file-nobody-listed.cfg" in tree.refused()
    (tree.root / "a-file-nobody-listed.cfg").unlink()
    tree.lookup()
    source = tree.root / READ[tree.name][0]
    source.rename(source.with_name(f"renamed-{source.name}"))
    assert "renamed-" in tree.refused()


def test_file_times_never_count(tree: Tree) -> None:
    tree.build()
    for path in READ[tree.name]:
        os.utime(tree.root / path, (4_000_000_000, 4_000_000_000))
    tree.lookup()


def test_the_fingerprint_depends_on_the_sdk_and_the_format(monkeypatch: pytest.MonkeyPatch) -> None:
    found = {"a": "1"}
    assert store.fingerprint("go", found) != store.fingerprint("rust", found)
    before = store.fingerprint("go", found)
    monkeypatch.setattr(store, "FORMAT", store.FORMAT + 1)
    assert store.fingerprint("go", found) != before


def test_the_toolchain_a_build_printed_is_recorded(go: Tree) -> None:
    files = go.begin()
    assert files is not None
    for needed in store.SPECS["go"].needed:
        (files / needed).write_text("x", encoding="utf-8")
    (files.parent / store.TOOLCHAIN).write_text("go version go9\n", encoding="utf-8")
    folder = go.finish()
    manifest = json.loads((folder / store.MANIFEST).read_text(encoding="utf-8"))
    assert "go version go9" in manifest["toolchain"]
    assert sorted(entry.name for entry in folder.iterdir()) == [store.FILES, store.MANIFEST]


# -- what cannot be examined ----------------------------------------------------------------------


def test_an_unreadable_source_refuses(go: Tree, monkeypatch: pytest.MonkeyPatch) -> None:
    go.build()
    real = store._sha256

    def broken(path: Path) -> str:
        if path.name == "client.go":
            raise PermissionError("denied")
        return real(path)

    monkeypatch.setattr(store, "_sha256", broken)
    assert "cannot be examined (PermissionError)" in go.refused()


def test_an_unreadable_folder_refuses(go: Tree, monkeypatch: pytest.MonkeyPatch) -> None:
    go.build()

    def walk(top: Path, onerror: object = None) -> list[object]:
        assert callable(onerror)
        onerror(PermissionError("denied"))
        return []

    monkeypatch.setattr(store.os, "walk", walk)
    assert "cannot be examined (PermissionError)" in go.refused()


def test_a_missing_sdk_folder_or_steps_file_refuses(go: Tree) -> None:
    go.build()
    (go.steps / "go.sh").unlink()
    assert "cannot be examined (FileNotFoundError)" in go.refused()
    shutil.rmtree(go.root)
    assert "cannot be examined" in go.refused()


@pytest.mark.skipif(os.name == "nt", reason="links need a privilege on Windows")
def test_a_linked_source_folder_refuses(go: Tree, tmp_path: Path) -> None:
    go.build()
    (tmp_path / "elsewhere").mkdir()
    (go.root / "linked").symlink_to(tmp_path / "elsewhere", target_is_directory=True)
    assert "linked is a linked folder" in go.refused()


# -- the store ------------------------------------------------------------------------------------


def test_nothing_stored_refuses_with_the_build_command(tree: Tree) -> None:
    reason = tree.refused()
    assert "is not built" in reason
    assert f"build-drivers.ps1 -Sdk {tree.name}" in reason


def test_a_build_is_found_under_its_label(tree: Tree) -> None:
    folder = tree.build()
    assert folder == tree.store / tree.name / tree.label()[: store.LABEL_LENGTH]
    assert tree.lookup() == folder / store.FILES


def test_begin_has_nothing_to_do_for_a_stored_build_unless_forced(tree: Tree) -> None:
    tree.build()
    assert tree.begin() is None
    assert tree.begin(force=True) is not None


def test_both_sides_of_a_branch_switch_stay_usable(go: Tree) -> None:
    first = go.build("first\n")
    go.write("client.go", text="two\n")
    second = go.build("second\n")
    assert go.lookup() == second / store.FILES
    go.write("client.go", text="one\n")
    assert go.lookup() == first / store.FILES
    assert (go.lookup() / "livedriver").read_text(encoding="utf-8") == "first\n"


@pytest.mark.parametrize("damage", ["changed", "missing", "extra"])
def test_a_stored_file_that_is_not_as_built_refuses(go: Tree, damage: str) -> None:
    files = go.build() / store.FILES
    if damage == "changed":
        (files / "livedriver").write_text("other\n", encoding="utf-8")
    elif damage == "missing":
        (files / "livedriver").unlink()
    else:
        (files / "extra").write_text("x", encoding="utf-8")
    reason = go.refused()
    assert "not as it was built" in reason
    assert ("extra" if damage == "extra" else "livedriver") in reason
    assert go.begin() is not None  # a damaged build is built again


@pytest.mark.skipif(os.name == "nt", reason="links need a privilege on Windows")
def test_a_link_in_the_stored_files_refuses(go: Tree, tmp_path: Path) -> None:
    files = go.build() / store.FILES
    content = (files / "livedriver").read_text(encoding="utf-8")
    (tmp_path / "other").write_text(content, encoding="utf-8")
    (files / "livedriver").unlink()
    (files / "livedriver").symlink_to(tmp_path / "other")
    assert "is a link" in go.refused()


@pytest.mark.parametrize(
    "text", ["", "not json", "[]", "{}", '{"format": 0, "sdk": "go", "fingerprint": "x"}']
)
def test_a_manifest_that_cannot_be_used_refuses(go: Tree, text: str) -> None:
    (go.build() / store.MANIFEST).write_text(text, encoding="utf-8")
    assert "is not built" in go.refused()


def test_only_the_full_fingerprint_matches_not_the_label(go: Tree) -> None:
    folder = go.build()
    manifest = json.loads((folder / store.MANIFEST).read_text(encoding="utf-8"))
    manifest["fingerprint"] = manifest["fingerprint"][: store.LABEL_LENGTH] + "0" * 48
    (folder / store.MANIFEST).write_text(json.dumps(manifest), encoding="utf-8")
    assert "not built from this source" in go.refused()


def test_another_sdks_build_under_the_label_refuses(go: Tree) -> None:
    folder = go.build()
    manifest = json.loads((folder / store.MANIFEST).read_text(encoding="utf-8"))
    manifest["sdk"] = "rust"
    (folder / store.MANIFEST).write_text(json.dumps(manifest), encoding="utf-8")
    assert "not built from this source" in go.refused()


# -- making a build -------------------------------------------------------------------------------


def test_a_source_changed_during_the_build_stores_nothing(go: Tree) -> None:
    files = go.begin()
    assert files is not None
    for needed in store.SPECS["go"].needed:
        (files / needed).write_text("x", encoding="utf-8")
    go.write("client.go", text="two\n")
    with pytest.raises(store.StoreError, match=r"changed while .*client\.go"):
        go.finish()
    assert "is not built" in go.refused()
    with pytest.raises(store.StoreError, match="no go driver build was begun"):
        go.finish()  # the staged files went with it


def test_a_source_edited_and_put_back_during_the_build_stores_nothing(go: Tree) -> None:
    """The content is the same again, but the build may have read the other one."""
    files = go.begin()
    assert files is not None
    for needed in store.SPECS["go"].needed:
        (files / needed).write_text("built from the other source", encoding="utf-8")
    go.write("client.go", text="two\n")
    go.write("client.go", text="one\n")
    os.utime(go.root / "client.go", (4_000_000_000, 4_000_000_000))
    with pytest.raises(store.StoreError, match=r"changed while .*client\.go"):
        go.finish()
    assert "is not built" in go.refused()


def test_a_second_begin_takes_the_staging_folder_from_the_first(go: Tree) -> None:
    """Two builds at once (the wrapper's lock prevents it): what the first left before the second
    began is never stored."""
    first = go.begin()
    assert first is not None
    (first / "livedriver").write_text("first", encoding="utf-8")
    go.begin()
    with pytest.raises(store.StoreError, match="left no livedriver"):
        go.finish()


def test_the_output_folder_of_a_running_javascript_test_does_not_count(tmp_path: Path) -> None:
    tree = Tree(tmp_path, "javascript")
    tree.build()
    tree.write("dist.tmp-123-abc/index.js")
    tree.lookup()
    tree.write("src/dist.tmp-1/index.js")  # only beside dist/
    assert "src/dist.tmp-1/index.js" in tree.refused()


def test_a_rename_held_up_by_another_program_is_tried_again(
    go: Tree, monkeypatch: pytest.MonkeyPatch
) -> None:
    real = Path.rename
    tries: list[int] = []

    def rename(self: Path, target: Path) -> Path:
        tries.append(1)
        if len(tries) < 3:
            raise PermissionError("in use")
        return real(self, target)

    monkeypatch.setattr(store.time, "sleep", lambda seconds: None)
    monkeypatch.setattr(Path, "rename", rename)
    go.build()
    go.lookup()
    assert len(tries) == 3


def test_a_file_error_while_storing_is_one_line_not_a_traceback(
    go: Tree, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    def broken(*args: object, **kwargs: object) -> Path:
        raise PermissionError("in use")

    monkeypatch.setattr(store, "finish", broken)
    assert store.main(["finish", "go"]) == 1
    assert "PermissionError" in capsys.readouterr().err


@pytest.mark.parametrize("content", [None, ""])
def test_a_build_without_a_needed_file_stores_nothing(tree: Tree, content: str | None) -> None:
    files = tree.begin()
    assert files is not None
    *others, last = store.SPECS[tree.name].needed
    for needed in others:
        (files / needed).parent.mkdir(parents=True, exist_ok=True)
        (files / needed).write_text("x", encoding="utf-8")
    if content is not None:
        (files / last).parent.mkdir(parents=True, exist_ok=True)
        (files / last).write_text(content, encoding="utf-8")
    with pytest.raises(store.StoreError, match="nothing is stored"):
        tree.finish()
    assert "is not built" in tree.refused()


def test_begin_starts_from_an_empty_folder(go: Tree) -> None:
    files = go.begin()
    assert files is not None
    (files / "left-over").write_text("x", encoding="utf-8")
    again = go.begin()
    assert again == files and list(again.iterdir()) == []


def test_the_last_three_builds_of_an_sdk_are_kept(go: Tree, tmp_path: Path) -> None:
    other = go.store / "rust" / "untouched"
    other.mkdir(parents=True)
    labels = []
    for number in range(5):
        go.write("client.go", text=f"{number}\n")
        labels.append(go.build().name)
    (go.store / "go" / "half-made").mkdir()
    go.write("client.go", text="last\n")
    labels.append(go.build().name)
    assert sorted(p.name for p in (go.store / "go").iterdir()) == sorted(labels[-3:])
    assert other.is_dir()


# -- the real SDK folders -------------------------------------------------------------------------


@pytest.mark.parametrize("name", SDKS)
def test_the_real_folders_give_a_fingerprint_over_the_files_that_matter(name: str) -> None:
    root = REPO / store.SPECS[name].folder
    if not root.is_dir():
        pytest.skip("a single-language export")
    found = store.inputs(name, root)
    for path in ("Dockerfile", "compose.yaml", store.STEPS_INPUT):
        assert path in found
    real = {
        "javascript": ["src/index.ts", "package-lock.json", "tests/live_orders/driver.ts"],
        "java": ["pom.xml", "src/main/java/module-info.java",
                 "src/test/java/in/tradesmartonline/sdk/liveorders/Driver.java"],
        "dotnet": ["global.json", "nuget.config", "src/TradeSmart/packages.lock.json",
                   "tests/TradeSmart.LiveDriver.Offline/Program.cs"],
        "go": ["go.sum", "engine.go", "tests/livedriver/main.go"],
        "rust": ["Cargo.lock", "livedriver/src/main.rs", "scripts/build-livedriver.sh"],
    }[name]  # fmt: skip
    assert [path for path in real if path not in found] == []
    stray = ("/obj/", "/target/", "/node_modules/", "/docs/", "/dist/", "/.live-results/")
    assert [path for path in found if any(part in f"/{path}" for part in stray)] == []
    assert [path for path in found if path.startswith("bin/")] == []


def test_every_sdk_has_build_steps_with_unix_line_ends() -> None:
    assert list(store.SPECS) == SDKS
    for name in SDKS:
        text = (store.STEPS_ROOT / f"{name}.sh").read_bytes()
        assert text.startswith(b"#!/bin/sh\n") and b"\r" not in text
        assert b"set -eu" in text and b"toolchain.txt" in text
        # Built in a private copy of the source: no shared output folder, no older object file, and
        # nothing written into the checkout.
        copy = f"tar -C /repo/sdk-{name} ".encode()
        assert text.count(b"/repo/") == 1 and copy in text
        assert b"cd /tmp/driver-build\n" in text
        assert b"| tar" not in text  # a pipe would hide a source file that could not be read


def test_the_command_line_names_what_it_did(
    go: Tree, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(store, "REPO", go.root.parent)
    monkeypatch.setattr(store, "STORE_ROOT", go.store)
    assert store.main(["check", "go"]) == 1
    assert "build-drivers.ps1 -Sdk go" in capsys.readouterr().err
    assert store.main(["finish", "go"]) == 1
    capsys.readouterr()
    assert store.main(["begin", "go"]) == 0
    assert capsys.readouterr().out == "build\n"
    for needed in store.SPECS["go"].needed:
        (go.store / store.STAGING / "go" / store.FILES / needed).write_text("x", encoding="utf-8")
    assert store.main(["finish", "go"]) == 0
    assert capsys.readouterr().out.startswith("stored go ")
    assert store.main(["check", "go"]) == 0
    assert capsys.readouterr().out.startswith("current go ")
    assert store.main(["begin", "go"]) == 0
    assert capsys.readouterr().out == "current\n"
    assert store.main(["begin", "go", "--force"]) == 0
    assert capsys.readouterr().out == "build\n"
