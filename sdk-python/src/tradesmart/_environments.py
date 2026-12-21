"""Environments: production and the sandbox (TradeSmart's UAT server), spec 6.8.

The effective environment is decided when a client or stream is built: the config's
``environment`` when set; else, in ``from_env()`` only, ``TRADESMART_ENVIRONMENT``; else
``production``. In the sandbox every address left at its production default is replaced by the
sandbox address, and the production host is refused in the three other addresses. Each
environment reads only its own variables and its own token file.
"""

from __future__ import annotations

import dataclasses
import os
from pathlib import Path
from typing import Literal, NamedTuple
from urllib.parse import urlsplit

from tradesmart._logging import get_logger
from tradesmart.config import (
    SANDBOX_AUTHORIZE_URL,
    SANDBOX_BASE_URL,
    SANDBOX_SCRIPT_MASTER_BASE_URL,
    SANDBOX_WS_URL,
    ClientConfig,
    Environment,
)
from tradesmart.errors import ConfigurationError

PRODUCTION_HOST = "v2api.tradesmartonline.in"
# Derived from the published constant: the sandbox host is never written on its own.
SANDBOX_HOST = urlsplit(SANDBOX_BASE_URL).hostname or ""
VARIABLE = "TRADESMART_ENVIRONMENT"
_PROG = "python -m tradesmart"
_LOGIN = f"{_PROG} login"
_log = get_logger()

# Added to a sandbox ``from_env()`` error, and printed by the login command, when
# ``TRADESMART_ENVIRONMENT`` chose the sandbox (neither the config nor ``--sandbox``).
VARIABLE_NOTE = (
    f"(selected by {VARIABLE}=sandbox; unset it, or set it to production, for your live account)"
)
# Added to the save and logout refusals when ``TRADESMART_ENVIRONMENT`` decided the run's
# environment: the suggested command is the other environment's and cannot run while it is set.
UNSET_VARIABLE_FIRST = f" (unset {VARIABLE} first)"
_DEFAULT_PORTS = {"https": 443, "wss": 443, "http": 80, "ws": 80}

# The production defaults (as stored after validation) and their sandbox replacements.
_DEFAULTS = ClientConfig()
_SANDBOX_ADDRESSES = {
    "base_url": SANDBOX_BASE_URL,
    "ws_url": SANDBOX_WS_URL,
    "authorize_url": SANDBOX_AUTHORIZE_URL,
    "script_master_base_url": SANDBOX_SCRIPT_MASTER_BASE_URL,
}
# The addresses that may never name the production host in the sandbox (the script master is
# shared with production, so it is exempt).
_GUARDED = ("base_url", "ws_url", "authorize_url")


class EnvVariables(NamedTuple):
    """The names of the variables one environment reads (and never the other's)."""

    client_id: str
    access_token: str
    app_key: str
    secret_key: str
    token_file: str


VARIABLES: dict[Environment, EnvVariables] = {
    "production": EnvVariables(
        "TRADESMART_CLIENT_ID",
        "TRADESMART_ACCESS_TOKEN",
        "TRADESMART_APP_KEY",
        "TRADESMART_SECRET_KEY",
        "TRADESMART_TOKEN_FILE",
    ),
    "sandbox": EnvVariables(
        "TRADESMART_SANDBOX_CLIENT_ID",
        "TRADESMART_SANDBOX_ACCESS_TOKEN",
        "TRADESMART_SANDBOX_APP_KEY",
        "TRADESMART_SANDBOX_SECRET_KEY",
        "TRADESMART_SANDBOX_TOKEN_FILE",
    ),
}


def login_command(environment: Environment) -> str:
    """The login command of ``environment`` (``... --sandbox`` for the sandbox)."""
    return f"{_LOGIN} --sandbox" if environment == "sandbox" else _LOGIN


def logout_command(environment: Environment) -> str:
    """The logout command of ``environment`` (``... --sandbox`` for the sandbox)."""
    return f"{_PROG} logout --sandbox" if environment == "sandbox" else f"{_PROG} logout"


def describe(environment: Environment) -> str:
    """``the sandbox`` or ``production``, as the token-file refusal names an environment."""
    return "the sandbox" if environment == "sandbox" else "production"


def selected_by_variable() -> Environment | None:
    """``TRADESMART_ENVIRONMENT``: trimmed, case ignored, blank = ``None``.

    Any other value raises ``ConfigurationError`` (never a fall-back to production).
    """
    value = os.environ.get(VARIABLE, "").strip()
    if not value:
        return None
    # ASCII-only case folding: a look-alike such as U+017F (long s) is refused, never folded.
    value = value.lower() if value.isascii() else value
    if value == "production":
        return "production"
    if value == "sandbox":
        return "sandbox"
    raise ConfigurationError(f"{VARIABLE} must be 'production' or 'sandbox'")


def _host(url: str) -> str | None:
    """The host part of ``url`` as written (``None`` when there is none).

    ``urlsplit`` refuses some netlocs (for example characters that normalise to ``/`` or ``@``);
    then the raw text between ``//`` and the next ``/``, ``?`` or ``#`` is returned, so the
    non-ASCII test still sees it.
    """
    try:
        return urlsplit(url).hostname
    except ValueError:
        rest = url.partition("://")[2]
        for mark in "/?#":
            rest = rest.split(mark, 1)[0]
        return rest or None


def _authority(url: str) -> str:
    """The text between the first ``//`` and the next ``/``, ``?`` or ``#``.

    The whole value when it has no ``//``. Raw text: nothing decoded, nothing lower-cased.
    """
    head, sep, rest = url.partition("//")
    if not sep:
        rest = head
    for mark in "/?#":
        rest = rest.split(mark, 1)[0]
    return rest


def _raw_host(url: str) -> str | None:
    """The host part of ``url`` as written, before any lower-casing.

    ``urlsplit(...).hostname`` lower-cases, and U+212A (Kelvin sign) lower-cases to an ASCII
    ``k``; so the raw netloc is used, without its user information, port or IPv6 brackets.
    """
    try:
        netloc = urlsplit(url).netloc
    except ValueError:
        netloc = _authority(url.partition("://")[2])
    netloc = netloc.rpartition("@")[2]
    if netloc.startswith("[") and "]" in netloc:
        host = netloc[1 : netloc.index("]")]
    else:
        host = netloc.partition(":")[0]
    return host or None


def _has_non_ascii_host(url: str) -> bool:
    """Whether ``url``'s host holds a non-ASCII character.

    IDNA (httpx, the socket codec) maps look-alikes such as the full stops U+3002, U+FF0E and
    U+FF61 to ``.``, so in the sandbox a non-ASCII host is refused before the production-host
    test (which compares ASCII text only). The raw host is tested, before any lower-casing.
    """
    host = _raw_host(url)
    return host is not None and not host.isascii()


def _has_encoded_host(url: str) -> bool:
    """Whether ``url``'s authority holds a ``%`` or a ``\\``.

    A browser decodes ``v2api%2Etradesmartonline.in`` and reads ``\\`` as ``/``, so either can
    reach the production host; in the sandbox both are refused before the production-host test.
    """
    authority = _authority(url)
    return "%" in authority or "\\" in authority


def _is_host(url: str, expected: str) -> bool:
    """Whether ``url``'s host is ``expected`` (case ignored, one trailing dot ignored)."""
    host = _host(url)
    if host is None:
        return False
    return host.lower().removesuffix(".") == expected


def _is_production_host(url: str) -> bool:
    """Whether ``url``'s host is the production host (case ignored, one trailing dot ignored)."""
    return _is_host(url, PRODUCTION_HOST)


def display_host(url: str) -> str:
    """The host of ``url`` as the authentication note names it: lower case, without user
    information, path or scheme; ``:<port>`` only when the URL names a port other than its
    scheme's default (443 for https and wss, 80 for http and ws); an IPv6 address in brackets."""
    try:
        parts = urlsplit(url)
        host = parts.hostname
        port = parts.port
    except ValueError:
        return _authority(url.partition("://")[2]).rpartition("@")[2].lower()
    if host is None:
        return ""
    if ":" in host:
        host = f"[{host}]"
    if port is not None and port != _DEFAULT_PORTS.get(parts.scheme.lower()):
        host = f"{host}:{port}"
    return host


def resolve(config: ClientConfig, *, from_env: bool) -> ClientConfig:
    """``config`` with its effective environment set and its final addresses.

    ``from_env`` reads ``TRADESMART_ENVIRONMENT`` (validated even when the config sets the
    environment; a value naming the other environment is a conflict). The plain constructors
    pass ``False`` and never read it. Returns ``config`` itself when nothing changes, so a
    resolved config resolves to itself.
    """
    variable = selected_by_variable() if from_env else None
    environment = config.environment
    if environment is None:
        environment = variable if variable is not None else "production"
    elif variable is not None and variable != environment:
        raise ConfigurationError(
            f"{VARIABLE}={variable} conflicts with the config's environment "
            f"'{environment}'; remove one"
        )
    changes: dict[str, str] = {}
    if environment == "sandbox":
        for name, address in _SANDBOX_ADDRESSES.items():
            current = getattr(config, name)
            if current == getattr(_DEFAULTS, name) and current != address:
                changes[name] = address
        final = {name: changes.get(name, getattr(config, name)) for name in _GUARDED}
        for name, url in final.items():  # every field's non-ASCII test first
            if _has_non_ascii_host(url):
                raise ConfigurationError(
                    f"environment 'sandbox' cannot use a non-ASCII host in {name}"
                )
        for name, url in final.items():  # then every field's encoded-host test
            if _has_encoded_host(url):
                raise ConfigurationError(
                    f"environment 'sandbox' cannot use an encoded host in {name}"
                )
        for name, url in final.items():
            if _is_production_host(url):
                raise ConfigurationError(
                    f"environment 'sandbox' cannot use the production host in {name}"
                )
    if config.environment == environment and not changes:
        return config
    return dataclasses.replace(config, environment=environment, **changes)  # type: ignore[arg-type]


Source = Literal["config", "variable", "default"]
"""What decided a ``from_env()`` environment: the config's ``environment``, the variable, or
neither (production by default)."""


def resolve_from_env(config: ClientConfig) -> tuple[ClientConfig, Source]:
    """``from_env()``'s :func:`resolve`, and what decided the environment (the notes of spec 6.8
    depend on it: the variable note when the variable chose the sandbox, the sandbox-login
    pointer's wording when the config set production)."""
    resolved = resolve(config, from_env=True)
    if config.environment is not None:
        return resolved, "config"
    return resolved, "variable" if selected_by_variable() is not None else "default"


def effective(config: ClientConfig) -> Environment:
    """The environment of a resolved ``config`` (``production`` when, unresolved, it is unset)."""
    return config.environment if config.environment is not None else "production"


def announce(config: ClientConfig) -> None:
    """Log what a client or stream built from the resolved ``config`` should say once.

    In the sandbox one INFO line. In production one WARNING per address on the sandbox host
    (a sandbox client's config reused for production keeps the sandbox addresses).
    """
    if config.environment == "sandbox":
        _log.info("sandbox environment: REST host %s", _host(config.base_url))
        return
    for name in _GUARDED:
        if _is_host(getattr(config, name), SANDBOX_HOST):
            _log.warning(
                "environment 'production' uses the sandbox host in %s; for the sandbox set "
                "environment sandbox; for production build the client from a default config, "
                "not from a sandbox client's config",
                name,
            )


def auth_note(config: ClientConfig, side: Literal["client", "stream"]) -> str:
    """`` (this client: <environment>, <REST host>)`` or `` (this stream: <environment>,
    <WebSocket host>)``: added to an authentication refusal the server sent."""
    url = config.base_url if side == "client" else config.ws_url
    return f" (this {side}: {effective(config)}, {display_host(url)})"


def save_refusal(
    path: Path, file_environment: Environment, *, path_arg: str, variable_set: bool = False
) -> str:
    """Why the login command does not save over ``path``, a login of ``file_environment``.

    ``path_arg`` is ``path`` as one command-line argument; ``variable_set``:
    ``TRADESMART_ENVIRONMENT`` is set (not blank), whether or not ``--sandbox`` decided: the
    command named is the other environment's and cannot run while it is set.
    """
    text = (
        f"{path} holds a {file_environment} login; use another --token-file, or remove it with: "
        f"{logout_command(file_environment)} --token-file {path_arg}"
    )
    return text + (UNSET_VARIABLE_FIRST if variable_set else "")


def logout_refusal(
    path: Path, file_environment: Environment, *, path_arg: str, variable_set: bool = False
) -> str:
    """Why ``logout`` does not remove ``path``, a login of ``file_environment`` (arguments as
    for :func:`save_refusal`)."""
    text = (
        f"{path} holds a {file_environment} login; not removed; remove it with: "
        f"{logout_command(file_environment)} --token-file {path_arg}"
    )
    return text + (UNSET_VARIABLE_FIRST if variable_set else "")
