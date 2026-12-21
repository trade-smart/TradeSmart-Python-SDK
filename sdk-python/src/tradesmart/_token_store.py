"""The per-user token file written by ``python -m tradesmart login``.

Location: ``TRADESMART_TOKEN_FILE`` when set; otherwise ``%APPDATA%\\tradesmart\\token.json`` on
Windows and ``$XDG_CONFIG_HOME/tradesmart/token.json`` (default ``~/.config/...``) elsewhere. The
sandbox (spec 6.8) keeps its login apart: ``TRADESMART_SANDBOX_TOKEN_FILE``, else
``sandbox-token.json`` in the same folder, holding ``"environment": "sandbox"``; a file of the
other environment is refused on read.

Content (JSON): ``client_id``, ``access_token``, ``issued_at`` and ``expires_at`` (ISO 8601 with
offset). The file is replaced atomically and created with mode ``0o600`` (owner read/write only).
On Windows the mode bits are not enforced; the file is protected by living inside the user's own
profile folder, which other non-administrator users cannot read. On POSIX, reading refuses (like
ssh) a file owned by another user or open to group/others. The loaded expiry never exceeds the
06:00 IST rule applied to ``issued_at``, and a file whose ``issued_at`` lies in the future (more
than a few minutes ahead of this computer's clock) is refused, so an edited file (or a wrong
clock at login) cannot extend local validity.

Nothing here logs or prints; error messages name the file but never echo its contents.
"""

from __future__ import annotations

import json
import os
import re
import secrets
import stat
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from tradesmart._environments import (
    VARIABLES,
    describe,
    login_command,
    logout_refusal,
    save_refusal,
)
from tradesmart.auth import AccessToken, next_expiry
from tradesmart.config import Environment

ENV_VAR = "TRADESMART_TOKEN_FILE"
_DIR_NAME = "tradesmart"
_FILE_NAME = "token.json"
SANDBOX_FILE_NAME = "sandbox-token.json"
# How far ``issued_at`` may lie ahead of this computer's clock (small clock differences).
_ISSUE_SKEW = timedelta(minutes=5)
# The file-environment judge reads at most this much (a token file is a few hundred bytes).
_JUDGE_CAP = 1 << 20


class TokenFileError(Exception):
    """The token file exists but cannot be used (unreadable, corrupt or incomplete)."""


class OtherEnvironmentLoginError(TokenFileError):
    """The token file holds the other environment's login; the message already names the login
    command of the client's environment (so a caller adds no second login hint)."""


@dataclass(frozen=True)
class SavedLogin:
    """A login read from the token file (the token stays masked in ``repr``)."""

    client_id: str
    token: AccessToken


def _os_name() -> str:
    """``os.name``, behind a seam so tests can exercise the Windows branch anywhere."""
    return os.name


def token_path(environment: Environment = "production") -> Path:
    """Where the token file of ``environment`` lives.

    Production: ``TRADESMART_TOKEN_FILE``, else the default ``token.json``. Sandbox:
    ``TRADESMART_SANDBOX_TOKEN_FILE``, else ``sandbox-token.json`` in the same folder (spec 6.8);
    neither reads the other's variable. The variable is stripped of surrounding whitespace; a
    blank value counts as unset. A relative value is made absolute against the current folder
    (``abspath`` keeps a symbolic link's own path), so the path printed by the login command
    names the same file everywhere.
    """
    override = os.environ.get(VARIABLES[environment].token_file, "").strip()
    if override:
        return Path(os.path.abspath(os.path.expanduser(override)))
    return default_token_path(environment)


def default_token_path(environment: Environment = "production") -> Path:
    """The per-user default token file of ``environment``, whatever the token-file variables
    say: ``token.json`` or ``sandbox-token.json`` in the per-user folder."""
    if _os_name() == "nt":
        appdata = os.environ.get("APPDATA")
        base = Path(appdata) if appdata else Path.home() / "AppData" / "Roaming"
    else:
        xdg = os.environ.get("XDG_CONFIG_HOME")
        base = Path(xdg) if xdg else Path.home() / ".config"
    name = SANDBOX_FILE_NAME if environment == "sandbox" else _FILE_NAME
    return base / _DIR_NAME / name


def save(
    client_id: str,
    token: AccessToken,
    path: Path | None = None,
    *,
    environment: Environment = "production",
) -> Path:
    """Write the login to ``path`` (default :func:`token_path`) atomically, owner-only.

    A sandbox login also stores ``"environment": "sandbox"``; a production login keeps the form
    of released versions (no such field). Raises ``OSError`` when the folder or file cannot be
    written; no partial file is left.
    """
    target = path if path is not None else token_path(environment)
    content = {
        "client_id": client_id,
        "access_token": token.access_token.get_secret_value(),
        "issued_at": token.issued_at.isoformat(timespec="seconds"),
        "expires_at": token.expires_at.isoformat(timespec="seconds"),
    }
    if environment == "sandbox":
        content["environment"] = "sandbox"
    return write_private(target, json.dumps(content))


def write_private(target: Path, payload: str) -> Path:
    """Write ``payload`` to ``target`` atomically: folder 0700, file 0600, no partial file.

    Shared by the token file and the saved-keys file. Raises ``OSError`` on failure.
    """
    target.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    temp = target.with_name(f".{target.name}.{secrets.token_hex(8)}.tmp")
    fd = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            if hasattr(os, "fchmod"):  # make the mode explicit whatever the umask
                os.fchmod(fh.fileno(), 0o600)
            fh.write(payload)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(temp, target)
    except BaseException:
        temp.unlink(missing_ok=True)
        raise
    return target


def _field(data: dict[str, Any], key: str, where: Path) -> str:
    """The non-blank string ``key``, trimmed (timestamps are trimmed before they are matched)."""
    value = data.get(key)
    if not isinstance(value, str) or not value.strip():
        raise TokenFileError(f"the saved login at {where} has no usable {key!r}")
    return value.strip()


# The only accepted form, on every Python version (``fromisoformat`` alone accepts more):
# YYYY-MM-DDTHH:MM:SS, optional 1-9 fraction digits, then Z / z or a +HH:MM / -HH:MM offset.
_TIMESTAMP = re.compile(
    r"(\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2})(?:\.(\d{1,9}))?([Zz]|[+-]\d{2}:\d{2})", re.ASCII
)


def _normalise_iso(text: str) -> str | None:
    """``text`` in a form ``fromisoformat`` reads, or ``None`` if not accepted.

    ``Z`` / ``z`` becomes ``+00:00`` (``fromisoformat`` refuses a lowercase ``z``) and the
    fraction is truncated or padded to 6 digits.
    """
    match = _TIMESTAMP.fullmatch(text)
    if match is None:
        return None
    stamp, fraction, offset = match.groups()
    if fraction is not None:
        stamp += "." + fraction[:6].ljust(6, "0")
    return stamp + ("+00:00" if offset in ("Z", "z") else offset)


def _timestamp(data: dict[str, Any], key: str, where: Path) -> datetime:
    normalised = _normalise_iso(_field(data, key, where))
    if normalised is None:
        raise TokenFileError(f"the saved login at {where} has an invalid {key!r}")
    try:
        value = datetime.fromisoformat(normalised)
    except ValueError:  # e.g. month 13 or hour 25
        raise TokenFileError(f"the saved login at {where} has an invalid {key!r}") from None
    if value.tzinfo is None or value.utcoffset() is None:  # pragma: no cover - the regex needs one
        raise TokenFileError(f"the saved login at {where} has an invalid {key!r}")
    return value


def private_file_problem(target: Path, info: os.stat_result, what: str) -> str | None:
    """On POSIX, like ssh: why a file owned by someone else or open to group/others is refused.

    ``what`` names the file in the message (``"saved login"``, ``"saved keys"``).
    """
    if _os_name() == "nt" or not hasattr(os, "geteuid"):
        return None  # Windows: the per-user profile folder protects the file
    if info.st_uid != os.geteuid():
        return f"the {what} at {target} is owned by another user; delete it and log in again"
    if stat.S_IMODE(info.st_mode) & 0o077:
        return (
            f"the {what} at {target} has unsafe permissions (group or others can access "
            "it); delete it and log in again, or restrict it with chmod 600"
        )
    return None


def _check_private(target: Path, info: os.stat_result) -> None:
    problem = private_file_problem(target, info, "saved login")
    if problem is not None:
        raise TokenFileError(problem)


def _environment_of(data: dict[str, Any]) -> Environment | None:
    """The file's environment: its ``environment`` field (absent = production), trimmed, case
    ignored (ASCII only: a look-alike such as U+017F is refused); ``None`` for any other value
    or a value that is not a string."""
    if "environment" not in data:
        return "production"
    value = data["environment"]
    if not isinstance(value, str) or not value.strip().isascii():
        return None
    text = value.strip().lower()
    if text == "production":
        return "production"
    if text == "sandbox":
        return "sandbox"
    return None


def _read_for_judging(path: Path) -> bytes | None:
    """The bytes of ``path`` when it is a regular file of at most ``_JUDGE_CAP`` bytes, else
    ``None``. Never blocks: a path that is not a regular file is never opened, the open is
    non-blocking where the platform has it, and the opened file must still be a regular file
    (spec 6.8). Permissions are not checked (a loose-mode file is judged)."""
    try:
        if not stat.S_ISREG(path.stat().st_mode):
            return None
        fd = os.open(path, os.O_RDONLY | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_BINARY", 0))
    except (OSError, ValueError):
        return None
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_size > _JUDGE_CAP:
            return None
        chunks: list[bytes] = []
        total = 0
        while total <= _JUDGE_CAP:
            chunk = os.read(fd, _JUDGE_CAP + 1 - total)
            if not chunk:
                break
            chunks.append(chunk)
            total += len(chunk)
        return None if total > _JUDGE_CAP else b"".join(chunks)
    except OSError:
        return None
    finally:
        os.close(fd)


def file_environment(path: Path) -> Environment | None:
    """The environment of the login in ``path``; ``None`` when there is no file or its
    environment cannot be read (not a regular file, over 1 MiB, unreadable, not a JSON object,
    an unknown ``environment``).

    Only the ``environment`` field is judged (the login command's save and logout refusals).
    """
    raw = _read_for_judging(path)
    if raw is None:
        return None
    try:
        data = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError, RecursionError):
        return None
    if not isinstance(data, dict):
        return None
    return _environment_of(data)


def refuse_save(
    path: Path, environment: Environment, *, path_arg: str, variable_set: bool = False
) -> str | None:
    """Why a login of ``environment`` must not be saved over ``path`` (another environment's
    login); ``None`` when it may (no file, the same environment, or an unreadable environment).

    ``path_arg``: ``path`` as one command-line argument (the removal command the refusal names);
    ``variable_set``: ``TRADESMART_ENVIRONMENT`` is set (not blank).
    """
    found = file_environment(path)
    if found is None or found == environment:
        return None
    return save_refusal(path, found, path_arg=path_arg, variable_set=variable_set)


def refuse_logout(
    path: Path, environment: Environment, *, path_arg: str, variable_set: bool = False
) -> str | None:
    """Why ``logout`` of ``environment`` must not remove ``path`` (another environment's login);
    ``None`` when it may (no file, the same environment, or an unreadable environment).
    Arguments as for :func:`refuse_save`."""
    found = file_environment(path)
    if found is None or found == environment:
        return None
    return logout_refusal(path, found, path_arg=path_arg, variable_set=variable_set)


def load(path: Path | None = None, *, environment: Environment = "production") -> SavedLogin | None:
    """Read the login of ``environment`` from ``path`` (default :func:`token_path`).

    ``None`` when there is none. Raises :class:`TokenFileError` when the file exists but cannot
    be used, also when it holds the other environment's login (checked first, spec 6.8).
    """
    target = path if path is not None else token_path(environment)
    try:
        info = target.stat()
        text = target.read_text(encoding="utf-8")
    except FileNotFoundError:
        return None
    except (OSError, UnicodeDecodeError):
        raise TokenFileError(f"the saved login at {target} cannot be read") from None
    _check_private(target, info)
    try:
        data = json.loads(text)
    except ValueError:
        raise TokenFileError(f"the saved login at {target} is not valid JSON") from None
    if not isinstance(data, dict):
        raise TokenFileError(f"the saved login at {target} is not a JSON object")
    saved_in = _environment_of(data)
    if saved_in is None:
        raise TokenFileError(f"the saved login at {target} has an invalid 'environment'")
    if saved_in != environment:
        raise OtherEnvironmentLoginError(
            f"the saved login at {target} is for {describe(saved_in)}; log in with: "
            f"{login_command(environment)}"
        )
    issued_at = _timestamp(data, "issued_at", target)
    if issued_at > datetime.now(UTC) + _ISSUE_SKEW:
        # Otherwise the 06:00 IST cap below, anchored on issued_at, would not bound anything.
        raise TokenFileError(
            f"the saved login at {target} has an 'issued_at' in the future (check this "
            "computer's clock); log in again"
        )
    # An edited file cannot extend the token's local validity past TradeSmart's 06:00 IST rule.
    expires_at = min(_timestamp(data, "expires_at", target), next_expiry(issued_at))
    token = AccessToken.model_validate(
        {
            "access_token": _field(data, "access_token", target),
            "issued_at": issued_at,
            "expires_at": expires_at,
        }
    )
    return SavedLogin(client_id=_field(data, "client_id", target), token=token)


def delete(path: Path | None = None) -> bool:
    """Remove the token file; ``False`` when there was none. Raises ``OSError`` on failure."""
    target = path if path is not None else token_path()
    try:
        target.unlink()
    except FileNotFoundError:
        return False
    return True
