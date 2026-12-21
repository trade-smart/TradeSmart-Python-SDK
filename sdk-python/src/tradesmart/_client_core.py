"""State and helpers shared by ``TradeSmart`` and ``AsyncTradeSmart`` (sans-IO)."""

from __future__ import annotations

import os
import re
from collections.abc import Mapping
from dataclasses import dataclass
from types import MappingProxyType
from typing import Any, Literal

from tradesmart import _token_store
from tradesmart._environments import (
    VARIABLE,
    VARIABLE_NOTE,
    VARIABLES,
    Source,
    effective,
    login_command,
)
from tradesmart._transport.codec import OK_STATS
from tradesmart.auth import AccessToken
from tradesmart.config import ClientConfig
from tradesmart.endpoints.base import Call, EndpointSpec
from tradesmart.errors import AuthenticationError, ConfigurationError
from tradesmart.models.base import WireValue, to_wire_value


def login_hint(config: ClientConfig) -> str:
    """``run `<login command>``` of the environment of a resolved ``config`` (spec 6.8)."""
    return f"run `{login_command(effective(config))}`"


# Rate group by endpoint name, used by the low-level ``request()`` escape hatch.
RATE_GROUPS = {
    "PlaceOrder": "orders",
    "PlaceMultiOrder": "orders",
    "ModifyOrder": "orders",
    "CancelOrder": "orders",
    "ExitSNOOrder": "orders",
    "GetQuotes": "quotes",
    "GetQuotesMultiple": "quotes",
    "TPSeries": "tpseries",
    "GetOptionChain": "option_chain",
}


# Endpoints that change state or credentials: never retried, even via request().
STATE_CHANGING_ENDPOINTS: frozenset[str] = frozenset(
    {
        "PlaceOrder",
        "PlaceMultiOrder",
        "ModifyOrder",
        "CancelOrder",
        "ExitSNOOrder",
        "GenAcsTok",
        "PlaceGTTOrder",
        "ModifyGTTOrder",
        "CancelGTTOrder",
        "PlaceOCOOrder",
        "ModifyOCOOrder",
        "CancelOCOOrder",
        "PlaceIceBergOrder",
        "ModifyIceBergOrder",
        "CancelIceBergOrder",
    }
)

# The documented success ``stat`` of the endpoints that do not answer ``Ok``; every other
# endpoint succeeds only on ``Ok``. Compared exactly, except the endpoints in
# ``SUCCESS_STATS_IGNORE_CASE``. Used by ``request()``.
SUCCESS_STATS: Mapping[str, frozenset[str]] = MappingProxyType(
    {
        "PlaceGTTOrder": frozenset({"Oi created"}),
        "ModifyGTTOrder": frozenset({"Oi replaced"}),
        "CancelGTTOrder": frozenset({"OI deleted"}),
        "PlaceOCOOrder": frozenset({"OI created"}),
        "ModifyOCOOrder": frozenset({"OI replaced"}),
        "CancelOCOOrder": frozenset({"OI deleted"}),
        "PlaceIceBergOrder": frozenset({"true"}),
        "ModifyIceBergOrder": frozenset({"true"}),
        "CancelIceBergOrder": frozenset({"true"}),
    }
)

# The endpoints whose success word compares ignoring letter case only (``casefold()`` on both
# sides; nothing trimmed or normalised): the test environment answers ``OI created`` for the
# documented ``Oi created`` (spec F32). The iceberg ``true`` stays exact.
SUCCESS_STATS_IGNORE_CASE: frozenset[str] = frozenset(
    {
        "PlaceGTTOrder",
        "ModifyGTTOrder",
        "CancelGTTOrder",
        "PlaceOCOOrder",
        "ModifyOCOOrder",
        "CancelOCOOrder",
    }
)

# The field a success reply must carry as a non-blank string (the GTT / OCO alert id).
ACK_ID_FIELDS: Mapping[str, str] = MappingProxyType(
    {
        name: "al_id"
        for name in (
            "PlaceGTTOrder",
            "ModifyGTTOrder",
            "CancelGTTOrder",
            "PlaceOCOOrder",
            "ModifyOCOOrder",
            "CancelOCOOrder",
        )
    }
)

# ``stat`` words that are a definite rejection on an endpoint (compared with ``casefold()``,
# nothing trimmed): ``Invalid Oi`` on the alert modify and cancel writes (an unknown alert id).
# Anywhere else (place writes, every other endpoint) the word stays an unknown outcome.
FAILURE_STATS: Mapping[str, frozenset[str]] = MappingProxyType(
    {
        name: frozenset({"Invalid Oi"})
        for name in ("ModifyGTTOrder", "CancelGTTOrder", "ModifyOCOOrder", "CancelOCOOrder")
    }
)

# Documented spelling of every endpoint the guards above know, keyed case-insensitively.
_CANONICAL: dict[str, str] = {
    name.lower(): name for name in (*RATE_GROUPS, *STATE_CHANGING_ENDPOINTS)
}
_ENDPOINT_NAME = re.compile(r"[A-Za-z]+")


def canonical_endpoint(endpoint: str) -> str:
    """Normalise a ``request()`` endpoint name so the safety guards cannot be bypassed.

    Surrounding whitespace and slashes are removed and the rest must be ASCII letters
    only. Known (state-changing or rate-limited) names match case-insensitively and are
    returned in their documented spelling, e.g. ``"placeorder"`` -> ``"PlaceOrder"``.
    """
    name = endpoint.strip().strip("/")
    if not _ENDPOINT_NAME.fullmatch(name):
        raise ConfigurationError(
            "endpoint must be a TradeSmart endpoint name made of ASCII letters only "
            "(for example 'Limits'), without slashes, dots or spaces"
        )
    return _CANONICAL.get(name.lower(), name)


# A token goes into the Authorization header: visible ASCII only (no space, no control).
_TOKEN_CHARS = re.compile(r"[\x21-\x7e]*")
_UNSENDABLE_MESSAGE = (
    "access_token must contain only printable ASCII characters (no spaces, line breaks "
    "or other control characters); check how the token was copied or read"
)


def clean_token(token: str | AccessToken | None) -> str | AccessToken | None:
    """Validate a token when it is set, before anything can be sent with it.

    A ``str`` token is stripped of surrounding whitespace (e.g. the newline of a token read
    from a file); a blank one counts as no token. Raises ``ConfigurationError`` for a
    token with a non-ASCII or control character, without echoing the value.
    """
    if token is None:
        return None
    if isinstance(token, AccessToken):
        if not _TOKEN_CHARS.fullmatch(token.access_token.get_secret_value()):
            raise ConfigurationError(_UNSENDABLE_MESSAGE)
        return token
    if not isinstance(token, str):
        raise ConfigurationError("access_token must be a str or an AccessToken")
    value = token.strip()
    if not _TOKEN_CHARS.fullmatch(value):
        raise ConfigurationError(_UNSENDABLE_MESSAGE)
    return value


@dataclass(frozen=True)
class MissingToken:
    """Why a ``from_env()`` client has no usable token (never secret), in three parts so the
    delayed error keeps the rules of spec 6.8: ``problem``; ``tail``, ``"; run `<login>`"`` or
    ``""`` when the problem already names the login command; ``note``, the variable note or the
    sandbox-login pointer (with its leading space) or ``""``, always at the very end.

    ``pointer_in_config``: ``None``, or the ``in_config`` of the sandbox-login pointer, which
    :attr:`note` then works out when the error is raised (a client that builds never looks for
    the per-user folder)."""

    problem: str
    tail: str
    fixed_note: str
    pointer_in_config: bool | None = None

    @property
    def note(self) -> str:
        """The note at the very end of the delayed error, worked out now."""
        if self.pointer_in_config is None:
            return self.fixed_note
        return _sandbox_login_note(in_config=self.pointer_in_config)


class Credentials:
    """Holds the access token and app keys privately (never exposed or shown in repr)."""

    def __init__(
        self,
        client_id: str,
        config: ClientConfig,
        *,
        access_token: str | AccessToken | None,
        app_key: str | None,
        secret_key: str | None,
    ) -> None:
        if not client_id:
            raise ConfigurationError("client_id must not be empty")
        self.client_id = client_id
        self._config = config
        self._token = clean_token(access_token)
        self._app_key = app_key
        self._secret_key = secret_key
        # Why from_env() found no usable token (e.g. the saved login expired); never secret.
        self.missing_token_reason: MissingToken | None = None

    def set_token(self, token: str | AccessToken) -> None:
        self._token = clean_token(token)

    def require_keys(self) -> tuple[str, str]:
        if not self._app_key or not self._secret_key:
            raise ConfigurationError(
                "app_key and secret_key are required to generate an access token"
            )
        return self._app_key, self._secret_key

    def require_app_key(self) -> str:
        if not self._app_key:
            raise ConfigurationError("app_key is required to build the authorize URL")
        return self._app_key

    def bearer(self) -> str:
        """Token provider handed to the transports."""
        token = self.current_token()
        if isinstance(token, AccessToken):
            return token.access_token.get_secret_value()
        return token

    def current_token(self) -> str | AccessToken:
        """The usable token as stored (raises ``AuthenticationError`` if missing/expired).

        A blank token counts as missing: nothing is sent with ``Authorization: Bearer ``.
        """
        token = self._token
        if isinstance(token, AccessToken):
            blank = not token.access_token.get_secret_value()
        else:
            blank = not token
        if blank:
            token = None
        missing = self.missing_token_reason
        if token is None and missing is not None:
            raise AuthenticationError(
                f"No access token set: {missing.problem}{missing.tail} or call "
                f"generate_session(){missing.note}",
                endpoint="",
                http_status=None,
            )
        if token is None:
            build = (
                "from_env() and environment='sandbox' (or TRADESMART_ENVIRONMENT=sandbox)"
                if effective(self._config) == "sandbox"
                else "from_env()"
            )
            raise AuthenticationError(
                "No access token set; call generate_session() or set_access_token(), or "
                f"{login_hint(self._config)} and build the client with {build}",
                endpoint="",
                http_status=None,
            )
        if isinstance(token, AccessToken):
            check_expiry(token, self._config)
        return token


def check_expiry(token: AccessToken, config: ClientConfig) -> None:
    """Raise ``AuthenticationError`` (with the login hint) if ``token`` has expired.

    Skipped when ``config.check_token_expiry`` is False.
    """
    if config.check_token_expiry and token.is_expired():
        raise AuthenticationError(
            f"Access token expired at {token.expires_at} "
            f"(tokens are valid until 06:00 IST); log in again, e.g. {login_hint(config)}",
            endpoint="",
            http_status=None,
        )


def _sandbox_login_note(*, in_config: bool) -> str:
    """For a production ``from_env()`` that found no saved login: a pointer to the per-user
    default sandbox login when that file exists (never read; never a path from a
    ``TRADESMART_SANDBOX_*`` variable, which production does not read); else ``""``.

    ``in_config``: the config itself set ``production``, where the variable would conflict, so
    the pointer names only the config.
    """
    try:
        path = _token_store.default_token_path("sandbox")
        exists = path.exists()
    except (OSError, RuntimeError):  # no home folder (RuntimeError), or a path it cannot stat
        return ""
    if not exists:
        return ""
    how = "in the config" if in_config else f"or {VARIABLE}=sandbox"
    return f" (a sandbox login exists at {path}; for the sandbox set environment sandbox {how})"


def _env(name: str) -> str | None:
    """An environment value without surrounding whitespace; ``None`` when unset or blank."""
    return os.environ.get(name, "").strip() or None


def env_kwargs(
    config: ClientConfig, *, allow_app_key: bool = True, source: Source = "default"
) -> tuple[dict[str, Any], MissingToken | None]:
    """Constructor arguments from the environment's variables, else its saved login.

    ``config`` is resolved (spec 6.8): its environment decides which variables and which token
    file are read; production reads ``TRADESMART_*``, the sandbox only ``TRADESMART_SANDBOX_*``
    (neither reads the other's). Client id: ``<CLIENT_ID>``, else the token file's. Token:
    ``<ACCESS_TOKEN>`` (only together with ``<CLIENT_ID>``), else the token file's (as an
    ``AccessToken``, so the 06:00 IST check applies) when it was issued for the same client id
    and environment. Without a usable token (and without ``<APP_KEY>`` for a programmatic
    login; ignored when ``allow_app_key`` is False, e.g. for a stream) this raises, pointing at
    the environment's login command. Every value is stripped; a blank one counts as unset.

    ``source``: what decided the environment (spec 6.8). When the variable chose the sandbox,
    every error (and the delayed one, through the returned :class:`MissingToken`) ends with the
    variable note. In production, when no saved login exists and the per-user default sandbox
    token file does (existence only, never read), the error points at it, naming only the
    config when the config set production.
    """
    environment = effective(config)
    names = VARIABLES[environment]
    hint = login_hint(config)
    note = f" {VARIABLE_NOTE}" if source == "variable" and environment == "sandbox" else ""
    client_id = _env(names.client_id)
    access_token: str | AccessToken | None = _env(names.access_token)
    app_key = _env(names.app_key) if allow_app_key else None
    if access_token is not None and client_id is None:
        # Never pair a token from the environment with the saved login's client id.
        raise ConfigurationError(
            f"{names.access_token} is set but {names.client_id} is not; set both, or "
            f"unset {names.access_token} and {hint} to use the saved login{note}"
        )
    path = _token_store.token_path(environment)
    saved: _token_store.SavedLogin | None = None
    problem = f"there is no saved login at {path}"
    # "; <hint>", or nothing when the problem already names the login command (spec 6.8).
    tail = f"; {hint}"
    # The sandbox-login pointer's in_config when it applies, else None: worked out only when an
    # error is raised, so a client that builds never looks for the per-user folder.
    pointer: bool | None = None

    def final_note() -> str:
        return note if pointer is None else _sandbox_login_note(in_config=pointer)

    if client_id is None or access_token is None:
        try:
            saved = _token_store.load(path, environment=environment)
        except _token_store.OtherEnvironmentLoginError as exc:
            problem, tail = str(exc), ""
        except _token_store.TokenFileError as exc:
            problem = str(exc)
        else:
            if saved is None and environment == "production":
                pointer = source == "config"
    if client_id is None:
        if saved is None:
            raise ConfigurationError(
                f"{names.client_id} is not set and {problem}{tail}{final_note()}"
            )
        client_id = saved.client_id
    expired = False
    if access_token is None and saved is not None:
        if saved.client_id.casefold() != client_id.casefold():
            problem = f"the saved login at {path} is for a different client id"
        elif config.check_token_expiry and saved.token.is_expired():
            expired = True
            problem = (
                f"the saved login at {path} expired at {saved.token.expires_at.isoformat()} "
                "(tokens are valid until 06:00 IST)"
            )
        else:
            access_token = saved.token
    if access_token is None and app_key is None:
        if expired:
            raise AuthenticationError(
                f"No usable access token: {problem}{tail}{final_note()}",
                endpoint="",
                http_status=None,
            )
        raise ConfigurationError(
            f"No access token: {names.access_token} is not set and {problem}{tail}{final_note()}"
        )
    kwargs = {
        "client_id": client_id,
        "access_token": access_token,
        "app_key": app_key,
        "secret_key": _env(names.secret_key),
    }
    return kwargs, (MissingToken(problem, tail, note, pointer) if access_token is None else None)


def build_raw_call(
    client_id: str,
    endpoint: str,
    payload: Mapping[str, Any],
    *,
    state_changing: bool,
    expect: Literal["object", "list"],
) -> Call[Any]:
    """Build a call for an arbitrary endpoint name; ``uid`` is appended when absent.

    The name is normalised by :func:`canonical_endpoint` (raises ``ConfigurationError``).
    """
    name = canonical_endpoint(endpoint)
    wire: dict[str, WireValue] = {}
    for key, value in payload.items():
        try:
            wire[key] = to_wire_value(value)
        except RecursionError:
            raise TypeError(f"payload value for {key!r}: nested too deeply (or cyclic)") from None
        except TypeError as exc:
            # Name only the top-level key: a nested path or value could carry a secret.
            raise TypeError(f"payload value for {key!r}: {exc}") from None
    wire.setdefault("uid", client_id)
    spec: EndpointSpec[Any] = EndpointSpec(
        name=name,
        parse=lambda body: body,
        state_changing=state_changing or name in STATE_CHANGING_ENDPOINTS,
        expect=expect,
        rate_group=RATE_GROUPS.get(name),
        success_stats=SUCCESS_STATS.get(name, OK_STATS),
        requires_ack_id=ACK_ID_FIELDS.get(name),
        stats_ignore_case=name in SUCCESS_STATS_IGNORE_CASE,
        failure_stats=FAILURE_STATS.get(name, frozenset()),
    )
    return Call(spec, wire)
