"""What counts as the public tree, and which strings must never appear in it.

Shared by the layout guard tests (``tests/unit/test_repo_layout.py``) and used by the export
script that builds the public repository, so both apply the same rules. The rules are pure
functions of repo-relative POSIX paths and of text (``is_public``, ``is_exempt``, ``scan``): the
export applies them to a file list and to a staging copy without touching the live tree.
``public_files`` is only a thin wrapper that walks a tree and applies ``is_public``.

Public tree: every file except the internal-only paths below. Public text files must not mention
``FORBIDDEN_PATTERNS`` or the internal UAT tooling (``INTERNAL_TOOL_PATTERNS``, and in Markdown
``INTERNAL_TOOL_DOC_PATTERNS``), except the files named by ``EXEMPT_FROM_REFERENCE_CHECK`` (an
explicit list). No public file may cite an internal review-ruling id (``PROCESS_ID_RE``).
"""

from __future__ import annotations

import fnmatch
import os
import re
from collections.abc import Iterator
from pathlib import Path, PurePosixPath

REPO_DIR = Path(__file__).resolve().parents[2]

# Internal-only at the repository root only (a public folder of that name deeper down is fine).
ROOT_ONLY_SKIPPED = frozenset(
    {"internal", ".claude", ".live-drivers", ".superpowers", ".worktrees"}
)

# Never public at any depth: VCS data, tool caches, build output (``target`` is Maven's), local
# editor/env folders, and the observations of the live suites (``sdk-*/.live-results``; they come
# from the test account). ``.git`` is a file, not a folder, in a git worktree, so the check applies
# to files too.
SKIPPED_ANYWHERE = frozenset(
    {
        ".git",
        ".live-results",
        ".venv",
        ".tox",
        ".idea",
        ".vscode",
        "node_modules",
        "dist",
        "build",
        "target",
        "htmlcov",
        "__pycache__",
        ".pytest_cache",
        ".mypy_cache",
        ".ruff_cache",
        ".hypothesis",
    }
)

# The .NET SDK's build output and test results (lower-case folder names) and its packages (file
# names, fnmatch, lower-case): gitignored in ``sdk-dotnet/``. Never public below ``sdk-dotnet/``
# (so the walked tree of the layout guards leaves them out), and never public at any depth in a
# .NET export (``PROFILE_NEVER_PUBLIC_NAMES``). The other profiles' rules elsewhere are unchanged.
DOTNET_SDK_FOLDER = "sdk-dotnet"
DOTNET_BUILD_OUTPUT = frozenset({"bin", "obj", "artifacts", "testresults"})
DOTNET_PACKAGES = ("*.nupkg", "*.snupkg")

# The Go SDK's build and test output: its binaries (`bin/`, lower-case folder name), its coverage
# profile and its test binaries (file names, fnmatch, lower-case); gitignored in ``sdk-go/``. Never
# public below ``sdk-go/`` (the walked tree), never public at any depth in a Go export. The Go
# profile is flattened (``GO_SDK_FOLDER`` becomes the export root) and refuses a folder named in
# ``GO_REFUSED_FOLDERS`` below ``sdk-go/``: an ``internal`` package would be left out by the
# root-only rule, ``dist`` and ``build`` are never public, so the module would not build.
GO_SDK_FOLDER = "sdk-go"
GO_BUILD_OUTPUT = frozenset({"bin"})
GO_BUILD_FILES = ("coverage.out", "*.test")
GO_REFUSED_FOLDERS = frozenset({"internal", "dist", "build"})

# The Rust SDK's build and test output directly below ``sdk-rust/`` (lower-case folder names): the
# live-order driver's binaries (``bin/``, copied there for the live-test harness) and the coverage
# report; gitignored in ``sdk-rust/`` (anchored there). Only these top-level folders: a ``bin/``
# deeper down is Cargo's binary-target folder (``examples/src/bin/``) and ships. Cargo's ``target``
# and ``.live-results`` are never public at any depth already. Never public below ``sdk-rust/`` in
# any profile (the walked tree).
RUST_SDK_FOLDER = "sdk-rust"
RUST_BUILD_OUTPUT = frozenset({"bin", "coverage"})

# File names (any depth, any case) that exist in the internal checkout only: agent instructions.
INTERNAL_ONLY_FILES = frozenset({"CLAUDE.md", "CLAUDE.local.md"})

# Untracked local files (by file name, fnmatch) that are never public.
LOCAL_FILE_PATTERNS = (".env", ".env.*", ".coverage", ".coverage.*")

# Strings that name internal material (case-insensitive). The bare word "internal" in prose is
# fine: only a path (``internal/``, or ``internal`` closing a link, code span or quote) is not.
# Open-item ids ("F19") are checked separately: they are defined in the public behaviour
# contract, see ``OPEN_ITEM_TABLE``.
FORBIDDEN_PATTERNS = (
    r"internal/",
    r"(?<![\w-])internal(?=[)\]`\"'>])",
    r"plot\.md",
    r"Master_Prompt",
    r"CLAUDE\.md",
    r"\.claude/",
    r"\.superpowers",
    r"docs/superpowers",
)
FORBIDDEN_RE = re.compile("|".join(FORBIDDEN_PATTERNS), re.IGNORECASE)

# The internal UAT tooling (owner, 2026-12-11, with the public sandbox): the login script's name is
# internal material in any public file. The internal environment's saved-file names are too, in
# documentation (Markdown) only: the SDKs' own source and tests name ``uat-credentials.json`` (the
# login command refuses a link to another environment's saved keys), and that stays. Public docs
# point clients to the sandbox switch (``--sandbox``), never to these internal names.
INTERNAL_TOOL_PATTERNS = (r"env_login",)
INTERNAL_TOOL_DOC_PATTERNS = (r"uat-token\.json", r"uat-credentials\.json")
INTERNAL_TOOL_DOC_SUFFIXES = (".md", ".markdown")
INTERNAL_TOOL_RE = re.compile("|".join(INTERNAL_TOOL_PATTERNS), re.IGNORECASE)
INTERNAL_TOOL_DOC_RE = re.compile("|".join(INTERNAL_TOOL_DOC_PATTERNS), re.IGNORECASE)

# Ids of internal review rulings (a letter and a number after "ruling"): they mean nothing in the
# public repository. Checked in every public file, the exempt ones included.
PROCESS_ID_RE = re.compile(r"\bruling\s+[A-Z]\d+\b", re.IGNORECASE)

# Tests about internal material are internal-only: they run in the internal checkout and are left
# out of the export.
# Matched case-insensitively (lower-case globs) in every SDK folder; fnmatch's ``*`` also
# matches ``/``, so the second glob covers every depth below ``tests/``.
INTERNAL_ONLY_TESTS = (
    "sdk-*/tests/test_internal_*.py",
    "sdk-*/tests/**/test_internal_*.py",
)

# Per-language export profiles (design D13: one public repository per language). A profile ships
# the shared material (root files, ``specifications/``, ``docs/``, the shared issue templates),
# its own ``sdk-<profile>/`` folder, and its own workflows; every other ``sdk-*`` folder and every
# workflow it does not list stay out. A workflow that no profile lists is exported nowhere.
PROFILES = ("python", "javascript", "java", "dotnet", "go", "rust")
PROFILE_WORKFLOWS = {
    "python": frozenset({"python-ci.yml", "release.yml", "install-check.yml"}),
    "javascript": frozenset({"javascript-ci.yml", "javascript-release.yml"}),
    "java": frozenset({"java-ci.yml", "java-release.yml"}),
    "dotnet": frozenset({"dotnet-ci.yml", "dotnet-release.yml"}),
    "go": frozenset({"go-ci.yml", "go-release.yml"}),
    "rust": frozenset({"rust-ci.yml", "rust-release.yml"}),
}
WORKFLOW_DIR = ".github/workflows/"

# The public GitHub repository of each profile: a ``blob/main`` or ``tree/main`` link to it is
# checked against that profile's exported tree, like a relative link.
PROFILE_REPO_URL = {
    "python": "https://github.com/trade-smart/TradeSmart-Python-SDK",
    "javascript": "https://github.com/trade-smart/TradeSmart-JavaScript-SDK",
    "java": "https://github.com/trade-smart/TradeSmart-Java-SDK",
    "dotnet": "https://github.com/trade-smart/TradeSmart-DotNet-SDK",
    "go": "https://github.com/trade-smart/TradeSmart-Go-SDK",
    "rust": "https://github.com/trade-smart/TradeSmart-Rust-SDK",
}

# Names (lower-case, any depth) and file-name patterns that a profile adds to the never-public
# names above. The Python profile adds none (its file list is unchanged). The Java profile adds
# Maven's build output and repository folders and every jar except the Maven Wrapper's own
# (``PROFILE_ALLOWED_JAR_FOLDER``; the export also pins that jar's bytes). The .NET profile adds
# ``bin``, ``obj``, ``artifacts``, ``TestResults``, ``*.nupkg`` and ``*.snupkg``. The Go profile
# adds ``bin``, ``coverage.out`` and ``*.test``. The Rust profile adds no name at any depth: its
# build output is ``target`` (never public anywhere) and the two top-level folders of
# ``RUST_BUILD_OUTPUT``, which ``is_public`` leaves out below ``sdk-rust/`` in every profile.
PROFILE_NEVER_PUBLIC_NAMES = {
    "python": frozenset(),
    "javascript": frozenset({"node_modules", "coverage"}),
    "java": frozenset({"target", ".m2"}),
    "dotnet": DOTNET_BUILD_OUTPUT,
    "go": GO_BUILD_OUTPUT,
    "rust": frozenset(),
}
PROFILE_NEVER_PUBLIC_FILES = {
    "python": (),
    "javascript": ("*.tgz",),
    "java": ("*.jar",),
    "dotnet": DOTNET_PACKAGES,
    "go": GO_BUILD_FILES,
    "rust": (),
}
# The one folder (lower-case) whose jars a profile still exports: the Maven Wrapper's.
PROFILE_ALLOWED_JAR_FOLDER = {
    "python": None,
    "javascript": None,
    "java": "sdk-java/.mvn/wrapper",
    "dotnet": None,
    "go": None,
    "rust": None,
}

# The files of ``sdk-<profile>/repo-root/`` are placed at the root of that profile's export,
# replacing the root file of the same name. The JavaScript, Java, .NET, Go and Rust profiles have
# such a folder; the Python profile keeps the internal root files (the root README is the Python
# public README). A placed file never replaces a file of the profile's own SDK folder (an export
# error, a collision).
PROFILE_ROOT_FOLDER = {
    "python": None,
    "javascript": "sdk-javascript/repo-root/",
    "java": "sdk-java/repo-root/",
    "dotnet": "sdk-dotnet/repo-root/",
    "go": "sdk-go/repo-root/",
    "rust": "sdk-rust/repo-root/",
}
# Profiles whose root folder also ships as itself (its SDK's tests read it there: the Java docs
# tests, the .NET signup-link tests). The JavaScript and Rust folders ship only at the placed paths
# (the JavaScript tests fall back to the root; no Rust test reads the folder).
# A kept folder's pages link relative to the root, so the link check reads them where they land.
PROFILE_ROOT_FOLDER_KEPT = frozenset({"java", "dotnet"})

# Profiles whose SDK folder is flattened to the export root (``sdk-go/go.mod`` → ``go.mod``): a Go
# module must sit at its repository's root. Its root folder (``sdk-go/repo-root/``) is placed at the
# root as for the other profiles and is not exported again.
PROFILE_FLATTENED = {"go": "sdk-go/"}
# Shared root files that the flattened module's own file of the same name replaces (the module's
# README is the repository page and the pkg.go.dev page; its CONTRIBUTING, CHANGELOG and NOTICE
# are the module's own).
PROFILE_MODULE_ROOT_FILES = {
    "go": frozenset({"README.md", "CONTRIBUTING.md", "CHANGELOG.md", "NOTICE"})
}
# The module's own files that the root folder's file of the same name replaces: the monorepo
# compose file and ignore rules (``..:/repo``, paths anchored below ``sdk-go/``) have public
# versions in ``repo-root/`` (``.:/repo``, anchored at the root).
PROFILE_ROOT_FOLDER_OVER_MODULE = {"go": frozenset({"compose.yaml", ".gitignore"})}

# Public files allowed to name the patterns, by repo-relative posix glob (fnmatch): ignore rules
# are not references; internal-only tests are not exported; this module and the layout guard
# hold the patterns (and their negative controls).
EXEMPT_FROM_REFERENCE_CHECK = (
    ".gitignore",
    *INTERNAL_ONLY_TESTS,
    "sdk-python/tests/_public_tree.py",
    "sdk-python/tests/unit/test_repo_layout.py",
)

OPEN_ITEM_TABLE = "specifications/sdk-behaviour.md"
OPEN_ITEM_RE = re.compile(r"\bF\d{1,3}\b")
# File types scanned for open-item ids (``F19``), by suffix, plus ``Dockerfile``.
OPEN_ITEM_FILES = frozenset(
    {".md", ".py", ".toml", ".yml", ".yaml", ".txt", ".sh", ".json", ".ps1"}
    | {".ts", ".js", ".mjs", ".cjs"}
    | {".java", ".xml", ".properties"}
    | {".cs", ".csproj", ".props", ".targets", ".slnx"}
    | {".go", ".mod"}
    | {".rs"}
)
_OPEN_ITEM_ROW = re.compile(r"^\|\s*(F\d{1,3})\s*\|", re.M)
# .NET fixed-point number formats in C# source (``ToString("F3")``, ``$"{x:F5}"``): not open-item
# ids. Only these exact shapes, only in ``.cs`` files.
_CSHARP_NUMBER_FORMAT = re.compile(r'(?<=")F\d{1,3}(?=")|(?<=:)F\d{1,3}(?=\})')

# Other brokers may be named only in the migration guides (spelled in pieces so that this file
# does not name them itself).
MIGRATION_GUIDES = "sdk-python/docs/migration/"
BROKER_RE = re.compile(
    r"\b("
    + "|".join(["zero" + "dha", "ki" + "te", "dh" + "an", "dh" + "anhq", "up" + "stox"])
    + r")\b",
    re.IGNORECASE,
)


_DRIVE = re.compile(r"^[A-Za-z]:")
_ROOT_ONLY_CF = frozenset(name.casefold() for name in ROOT_ONLY_SKIPPED)
_ANYWHERE_CF = frozenset(name.casefold() for name in SKIPPED_ANYWHERE)
_INTERNAL_FILES_CF = frozenset(name.casefold() for name in INTERNAL_ONLY_FILES)


def normalise(rel: str) -> str | None:
    """The repo-relative POSIX form of a listed path, or ``None`` when it is not one.

    Backslashes become ``/`` and leading ``./`` is dropped; absolute and drive paths, ``..``,
    inner ``.`` and empty segments (``a//b``, a trailing ``/``) are rejected.
    """
    rel = rel.replace("\\", "/")
    while rel.startswith("./"):
        rel = rel[2:]
    if not rel or rel.startswith("/") or _DRIVE.match(rel):
        return None
    if any(part in ("", ".", "..") for part in rel.split("/")):
        return None
    return rel


def is_public(rel: str) -> bool:
    """Whether the repo-relative path (file or folder) belongs in the public tree.

    The path is normalised first and classified case-insensitively, so ``INTERNAL/x`` and
    ``claude.md`` (the same files on a case-insensitive disk) are internal too.
    """
    norm = normalise(rel[:-1] if rel.endswith("/") else rel)
    if norm is None:
        return False
    parts = norm.casefold().split("/")
    if parts[0] in _ROOT_ONLY_CF or parts[-1] in _INTERNAL_FILES_CF:
        return False
    if any(part in _ANYWHERE_CF or part.endswith(".egg-info") for part in parts):
        return False
    if parts[0] == DOTNET_SDK_FOLDER and (
        any(part in DOTNET_BUILD_OUTPUT for part in parts[1:])
        or any(fnmatch.fnmatchcase(parts[-1], pattern) for pattern in DOTNET_PACKAGES)
    ):
        return False
    if parts[0] == GO_SDK_FOLDER and (
        any(part in GO_BUILD_OUTPUT for part in parts[1:])
        or any(fnmatch.fnmatchcase(parts[-1], pattern) for pattern in GO_BUILD_FILES)
    ):
        return False
    if parts[0] == RUST_SDK_FOLDER and len(parts) > 1 and parts[1] in RUST_BUILD_OUTPUT:
        return False
    return not any(fnmatch.fnmatchcase(parts[-1], pattern) for pattern in LOCAL_FILE_PATTERNS)


def is_internal_only_test(rel: str) -> bool:
    """Whether the path is an internal-only test (``sdk-*/tests/**/test_internal_*.py``)."""
    norm = normalise(rel)
    folded = (norm if norm is not None else rel.replace("\\", "/")).casefold()
    return any(fnmatch.fnmatchcase(folded, pattern) for pattern in INTERNAL_ONLY_TESTS)


def is_exported(rel: str, profile: str = "python") -> bool:
    """Whether the listed file goes into the public export of ``profile``: a well-formed path,
    public, not an internal-only test, and inside the profile (its own SDK folder, its own
    workflows, none of its extra never-public names). Overrides from the profile's root folder are
    the export's business, not this function's."""
    if profile not in PROFILES:
        raise ValueError(f"unknown export profile {profile!r}; choose one of {', '.join(PROFILES)}")
    if not is_public(rel) or is_internal_only_test(rel):
        return False
    norm = normalise(rel)
    if norm is None:  # is_public already rejects this; keep the type checker and readers honest
        return False
    folded = norm.casefold()
    parts = folded.split("/")
    if len(parts) > 1 and parts[0].startswith("sdk-") and parts[0] != f"sdk-{profile}":
        return False
    if (
        folded.startswith(WORKFLOW_DIR)
        and folded[len(WORKFLOW_DIR) :] not in (PROFILE_WORKFLOWS[profile])
    ):
        return False
    if any(part in PROFILE_NEVER_PUBLIC_NAMES[profile] for part in parts):
        return False
    if any(fnmatch.fnmatchcase(parts[-1], p) for p in PROFILE_NEVER_PUBLIC_FILES[profile]):
        jar_folder = PROFILE_ALLOWED_JAR_FOLDER[profile]
        return parts[-1].endswith(".jar") and "/".join(parts[:-1]) == jar_folder
    return True


def is_exempt(rel: str) -> bool:
    """Whether the public file may name the forbidden patterns."""
    return any(fnmatch.fnmatchcase(rel, pattern) for pattern in EXEMPT_FROM_REFERENCE_CHECK)


def internal_references(text: str) -> list[str]:
    """Forbidden strings found in ``text`` (empty when clean)."""
    return sorted({m.group(0) for m in FORBIDDEN_RE.finditer(text)})


def internal_tool_names(rel: str, text: str) -> list[str]:
    """Names of the internal UAT tooling in ``text`` of the public file ``rel`` (as written)."""
    found = {m.group(0) for m in INTERNAL_TOOL_RE.finditer(text)}
    if rel.casefold().endswith(INTERNAL_TOOL_DOC_SUFFIXES):
        found |= {m.group(0) for m in INTERNAL_TOOL_DOC_RE.finditer(text)}
    return sorted(found)


def scan(rel: str, text: str) -> list[str]:
    """Forbidden strings in the public file ``rel`` with content ``text`` (exempt files: none)."""
    if is_exempt(rel):
        return []
    return sorted({*internal_references(text), *internal_tool_names(rel, text)})


def public_files(root: Path = REPO_DIR) -> Iterator[Path]:
    """Every public file under ``root`` (a working tree), sorted."""
    for folder, dirs, files in os.walk(root):
        base = Path(folder).relative_to(root).as_posix()
        prefix = "" if base == "." else base + "/"
        dirs[:] = sorted(d for d in dirs if is_public(prefix + d))
        for name in sorted(files):
            if is_public(prefix + name):
                yield Path(folder) / name


def read_text(path: Path) -> str | None:
    """File text, or ``None`` for a binary or unreadable (for example vanished) file."""
    try:
        return path.read_text(encoding="utf-8")
    except (UnicodeDecodeError, OSError):
        return None


def names_internal_material(line: str) -> bool:
    """Stricter check for shipped code (``src/``): even the bare word "superpowers" is rejected."""
    return bool(internal_references(line)) or "superpowers" in line.lower()


_NOQA_COMMENT = re.compile(r"#\s*noqa\b[^\n]*", re.IGNORECASE)


def open_item_ids(text: str) -> set[str]:
    """Open-item ids (``F19``) named in ``text``; lint codes in ``# noqa`` comments are not ids."""
    return set(OPEN_ITEM_RE.findall(_NOQA_COMMENT.sub("", text)))


def defined_open_items(table_text: str) -> set[str]:
    """Open-item ids defined by a row of the contract's table (``| F19 | ...``)."""
    return set(_OPEN_ITEM_ROW.findall(table_text))


def undefined_open_items(rel: str, text: str, defined: set[str]) -> list[str]:
    """``"<rel>: F99"`` for each open-item id in a scanned file type that ``defined`` lacks."""
    path = PurePosixPath(rel)
    if path.suffix not in OPEN_ITEM_FILES and path.name != "Dockerfile":
        return []
    if path.suffix == ".cs":
        text = _CSHARP_NUMBER_FORMAT.sub("", text)
    return [f"{rel}: {item}" for item in sorted(open_item_ids(text) - defined)]


def other_broker_names(rel: str, text: str) -> list[str]:
    """Other brokers named in ``text`` (none allowed outside the migration guides)."""
    if rel.startswith(MIGRATION_GUIDES):
        return []
    return sorted({m.group(0) for m in BROKER_RE.finditer(text)})


def process_ids(text: str) -> list[str]:
    """Internal review-ruling ids cited in ``text`` (empty when clean)."""
    return sorted({m.group(0) for m in PROCESS_ID_RE.finditer(text)})


# --- Markdown links (shared by the layout guard's link test and the export's link check) --------

_FENCE = re.compile(r"^\s*(```|~~~)")
_INLINE_LINK = re.compile(
    r"!?\[(?:[^\]\\]|\\.)*\]\(\s*<?([^)\s>]+)>?(?:\s+[\"'(][^)]*[\"')])?\s*\)"
)
_REF_DEF = re.compile(r"^\s{0,3}\[[^\]]+\]:\s*<?(\S+?)>?(?:\s+.*)?$")
_HREF = re.compile(r"""\b(?:href|src)=["']([^"']+)["']""")
_CODE_SPAN = re.compile(r"(`+).+?\1")
_HEADING = re.compile(r"^\s{0,3}#{1,6}\s+(.*?)\s*#*\s*$")


def _prose_lines(text: str) -> list[str]:
    """Lines outside fenced code blocks, with inline code spans blanked out."""
    out, fenced = [], False
    for line in text.splitlines():
        if _FENCE.match(line):
            fenced = not fenced
            continue
        if not fenced:
            out.append(_CODE_SPAN.sub("", line))
    return out


def markdown_links(text: str) -> list[str]:
    """Link targets of a Markdown text: inline links and images, reference definitions and HTML
    ``href``/``src``; code spans and fenced blocks are skipped."""
    found: list[str] = []
    for line in _prose_lines(text):
        found += _INLINE_LINK.findall(line) + _HREF.findall(line)
        ref = _REF_DEF.match(line)
        if ref:
            found.append(ref.group(1))
    return found


def heading_anchors(text: str) -> set[str]:
    """GitHub heading slugs of a Markdown text (duplicates get ``-1``, ``-2``)."""
    seen: dict[str, int] = {}
    slugs = set()
    for line in text.splitlines():
        match = _HEADING.match(line)
        if not match:
            continue
        title = re.sub(r"\[([^\]]*)\]\([^)]*\)", r"\1", match.group(1))
        slug = re.sub(r"[^\w\- ]", "", title.lower().replace("`", "")).replace(" ", "-")
        count = seen.get(slug, 0)
        seen[slug] = count + 1
        slugs.add(slug if count == 0 else f"{slug}-{count}")
    return slugs
