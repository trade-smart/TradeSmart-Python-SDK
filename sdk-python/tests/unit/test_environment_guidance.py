"""Guidance between the two environments (spec 6.8, 4.2): the notes that tell a user which
environment a client is in and how to get to the other one.

The production warning for a sandbox host, the note on a server-side authentication refusal,
the notes ``from_env()`` adds when ``TRADESMART_ENVIRONMENT`` chose the sandbox or when only a
sandbox login exists, the read refusal without a second login hint, and the stream's
from-client refusal. All values are synthetic; the sandbox host is derived from the constants.
"""

from __future__ import annotations

import dataclasses
import json
import logging
from collections.abc import Callable
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import httpx
import pytest

from tradesmart import (
    SANDBOX_AUTHORIZE_URL,
    SANDBOX_BASE_URL,
    SANDBOX_WS_URL,
    AccessToken,
    APIError,
    AsyncTradeSmart,
    AsyncTradeSmartStream,
    AuthenticationError,
    ClientConfig,
    ConfigurationError,
    TradeSmart,
    TradeSmartStream,
    _environments,
    _token_store,
)
from tradesmart.auth import next_expiry
from tradesmart.models.base import IST

SANDBOX_HOST = urlsplit(SANDBOX_BASE_URL).hostname
assert SANDBOX_HOST is not None
GUARDED = ("base_url", "ws_url", "authorize_url")
SANDBOX_ADDRESSES = {
    "base_url": SANDBOX_BASE_URL,
    "ws_url": SANDBOX_WS_URL,
    "authorize_url": SANDBOX_AUTHORIZE_URL,
}
VARIABLE_NOTE = (
    "(selected by TRADESMART_ENVIRONMENT=sandbox; unset it, or set it to production, "
    "for your live account)"
)


def warning_text(field: str) -> str:
    return (
        f"environment 'production' uses the sandbox host in {field}; for the sandbox set "
        "environment sandbox; for production build the client from a default config, not from "
        "a sandbox client's config"
    )


def sandbox_login_note(path: Path) -> str:
    return (
        f" (a sandbox login exists at {path}; for the sandbox set environment sandbox or "
        "TRADESMART_ENVIRONMENT=sandbox)"
    )


Build = Callable[[ClientConfig], object]
BUILDERS = pytest.mark.parametrize(
    "build",
    [
        lambda config: TradeSmart("X", config=config),
        lambda config: AsyncTradeSmart("X", config=config),
        lambda config: TradeSmartStream("X", "tok", config=config),
        lambda config: AsyncTradeSmartStream("X", "tok", config=config),
    ],
    ids=["client", "async-client", "stream", "async-stream"],
)
CLIENTS = pytest.mark.parametrize("cls", [TradeSmart, AsyncTradeSmart])
STREAMS = pytest.mark.parametrize("stream_cls", [TradeSmartStream, AsyncTradeSmartStream])
Client = type[TradeSmart] | type[AsyncTradeSmart]


def _token(text: str = "saved-token-1", *, expired: bool = False) -> AccessToken:
    issued = datetime.now(IST) - (timedelta(days=3) if expired else timedelta(minutes=1))
    return AccessToken.model_validate(
        {"access_token": text, "issued_at": issued, "expires_at": next_expiry(issued)}
    )


def _warnings(caplog: pytest.LogCaptureFixture) -> list[str]:
    return [
        r.getMessage()
        for r in caplog.records
        if r.name == "tradesmart" and r.levelno == logging.WARNING
    ]


# ----------------------------------------------------------------------------- the warning


@BUILDERS
@pytest.mark.parametrize("field", GUARDED)
def test_production_with_a_sandbox_host_warns_once_per_field(
    caplog: pytest.LogCaptureFixture, build: Build, field: str
) -> None:
    config = ClientConfig(**{field: SANDBOX_ADDRESSES[field]})
    with caplog.at_level(logging.WARNING, logger="tradesmart"):
        build(config)
    assert _warnings(caplog) == [warning_text(field)]


@BUILDERS
def test_every_sandbox_field_warns_in_field_order(
    caplog: pytest.LogCaptureFixture, build: Build
) -> None:
    with caplog.at_level(logging.WARNING, logger="tradesmart"):
        build(ClientConfig(environment="production", **SANDBOX_ADDRESSES))
    assert _warnings(caplog) == [warning_text(field) for field in GUARDED]


@pytest.mark.parametrize(
    "url",
    [
        f"https://{SANDBOX_HOST.upper()}/x",
        f"https://{SANDBOX_HOST}./x",
        f"https://user@{SANDBOX_HOST}:8443/x",
    ],
    ids=["upper-case", "trailing-dot", "user-and-port"],
)
def test_sandbox_host_is_judged_like_the_production_host(
    caplog: pytest.LogCaptureFixture, url: str
) -> None:
    with caplog.at_level(logging.WARNING, logger="tradesmart"):
        TradeSmart("X", config=ClientConfig(base_url=url))
    assert _warnings(caplog) == [warning_text("base_url")]


def test_a_host_that_merely_contains_the_sandbox_host_does_not_warn(
    caplog: pytest.LogCaptureFixture,
) -> None:
    with caplog.at_level(logging.WARNING, logger="tradesmart"):
        TradeSmart("X", config=ClientConfig(base_url=f"https://{SANDBOX_HOST}.example/x"))
    assert _warnings(caplog) == []


@CLIENTS
@pytest.mark.parametrize("environment", ["production", None])
def test_resolved_sandbox_config_reused_for_production_warns(
    cls: Client, caplog: pytest.LogCaptureFixture, environment: Any
) -> None:
    sandbox = cls("X", config=ClientConfig(environment="sandbox"))
    reused = dataclasses.replace(sandbox.config, environment=environment)
    with caplog.at_level(logging.WARNING, logger="tradesmart"):
        client = cls("X", config=reused)
    assert client.environment == "production"
    assert _warnings(caplog) == [warning_text(field) for field in GUARDED]


@BUILDERS
def test_sandbox_and_production_defaults_do_not_warn(
    caplog: pytest.LogCaptureFixture, build: Build
) -> None:
    with caplog.at_level(logging.WARNING, logger="tradesmart"):
        build(ClientConfig(environment="sandbox"))
        build(ClientConfig())
        build(ClientConfig(environment="production"))
    assert _warnings(caplog) == []


@CLIENTS
def test_from_env_warns_once_per_field(
    cls: Client, caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("TRADESMART_CLIENT_ID", "PRODID1")
    monkeypatch.setenv("TRADESMART_ACCESS_TOKEN", "production-token-1")
    with caplog.at_level(logging.WARNING, logger="tradesmart"):
        cls.from_env(config=ClientConfig(base_url=SANDBOX_BASE_URL))
    assert _warnings(caplog) == [warning_text("base_url")]


# ----------------------------------------------------------------------------- the auth note


@pytest.mark.parametrize(
    ("config", "side", "note"),
    [
        (ClientConfig(), "client", " (this client: production, v2api.tradesmartonline.in)"),
        (
            ClientConfig(environment="sandbox"),
            "client",
            f" (this client: sandbox, {SANDBOX_HOST})",
        ),
        (ClientConfig(), "stream", " (this stream: production, v2api.tradesmartonline.in)"),
        (
            ClientConfig(environment="sandbox"),
            "stream",
            f" (this stream: sandbox, {SANDBOX_HOST})",
        ),
        (
            ClientConfig(base_url="https://User@Proxy.Example:8443/api/v2?x=1"),
            "client",
            " (this client: production, proxy.example:8443)",
        ),
        (
            ClientConfig(base_url="https://proxy.example:443/api"),
            "client",
            " (this client: production, proxy.example)",
        ),
        (
            ClientConfig(base_url="http://127.0.0.1:80/api"),
            "client",
            " (this client: production, 127.0.0.1)",
        ),
        (
            ClientConfig(base_url="http://127.0.0.1:443/api"),
            "client",
            " (this client: production, 127.0.0.1:443)",
        ),
        (
            ClientConfig(ws_url="ws://[::1]:8765/"),
            "stream",
            " (this stream: production, [::1]:8765)",
        ),
        (
            ClientConfig(ws_url="wss://proxy.example:443/x/"),
            "stream",
            " (this stream: production, proxy.example)",
        ),
    ],
)
def test_auth_note(config: ClientConfig, side: Any, note: str) -> None:
    resolved = _environments.resolve(config, from_env=False)
    assert _environments.auth_note(resolved, side) == note


def _client_answering(
    cls: Client, status: int, body: str, config: ClientConfig | None = None
) -> TradeSmart | AsyncTradeSmart:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(status, text=body)

    transport = httpx.MockTransport(handler)
    http: Any = (
        httpx.Client(transport=transport)
        if cls is TradeSmart
        else httpx.AsyncClient(transport=transport)
    )
    return cls(
        "TEST123",
        access_token="synthetic-token",
        app_key="synthetic-app-key",
        secret_key="synthetic-secret",
        config=config or ClientConfig(max_retries=0),
        http_client=http,
    )


async def _call(client: TradeSmart | AsyncTradeSmart, name: str, *args: Any) -> Any:
    result = getattr(client, name)(*args)
    if isinstance(client, AsyncTradeSmart):
        result = await result
    return result


@CLIENTS
@pytest.mark.parametrize(
    ("status", "body", "message"),
    [
        (
            200,
            '{"stat":"Not_Ok","emsg":"Session Expired : Invalid Session Key"}',
            "Limits failed: Session Expired : Invalid Session Key",
        ),
        (401, "<html>unauthorised</html>", "Limits failed: HTTP 401"),
        (403, '{"stat":"Not_Ok"}', "Limits failed (no error message from the server)"),
    ],
    ids=["emsg", "status-not-json", "status-no-emsg"],
)
async def test_server_auth_error_names_the_client_environment_and_host(
    cls: Client, status: int, body: str, message: str
) -> None:
    client = _client_answering(cls, status, body)
    with pytest.raises(AuthenticationError) as caught:
        await _call(client, "margins")
    expected = f"{message} (this client: production, v2api.tradesmartonline.in)"
    assert str(caught.value) == expected
    assert caught.value.message == expected


@CLIENTS
async def test_sandbox_server_auth_error_names_the_sandbox(cls: Client) -> None:
    client = _client_answering(
        cls,
        200,
        '{"stat":"Not_Ok","emsg":"Invalid Access Token"}',
        ClientConfig(environment="sandbox", max_retries=0),
    )
    with pytest.raises(AuthenticationError) as caught:
        await _call(client, "margins")
    assert str(caught.value) == (
        f"Limits failed: Invalid Access Token (this client: sandbox, {SANDBOX_HOST})"
    )


@CLIENTS
async def test_other_server_errors_get_no_note(cls: Client) -> None:
    client = _client_answering(cls, 200, '{"stat":"Not_Ok","emsg":"Something else"}')
    with pytest.raises(APIError) as caught:
        await _call(client, "margins")
    assert not isinstance(caught.value, AuthenticationError)
    assert str(caught.value) == "Limits failed: Something else"


@CLIENTS
async def test_refused_gen_acs_tok_names_the_client_environment(cls: Client) -> None:
    client = _client_answering(cls, 200, '{"stat":"Not_Ok","emsg":"Invalid App Key"}')
    with pytest.raises(AuthenticationError) as caught:
        await _call(client, "generate_session", "code-1")
    assert str(caught.value) == (
        "GenAcsTok failed: Invalid App Key (this client: production, v2api.tradesmartonline.in)"
    )


@CLIENTS
async def test_local_token_errors_get_no_note(cls: Client) -> None:
    client = cls("TEST123")
    with pytest.raises(AuthenticationError) as caught:
        await _call(client, "margins")
    assert "this client:" not in str(caught.value)


# ----------------------------------------------------------------------------- from_env notes


@pytest.fixture
def default_folder(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    """The per-user default token folder (no token-file variable set)."""
    monkeypatch.delenv("TRADESMART_TOKEN_FILE", raising=False)
    monkeypatch.delenv("TRADESMART_SANDBOX_TOKEN_FILE", raising=False)
    monkeypatch.setattr(_token_store, "_os_name", lambda: "posix")
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
    for name in (
        "TRADESMART_CLIENT_ID",
        "TRADESMART_ACCESS_TOKEN",
        "TRADESMART_APP_KEY",
        "TRADESMART_SECRET_KEY",
    ):
        monkeypatch.delenv(name, raising=False)
    return tmp_path / "tradesmart"


def _write_login(path: Path, *, environment: str | None, expired: bool = False) -> None:
    _token_store.save(
        "TEST123",
        _token(expired=expired),
        path,
        environment="sandbox" if environment == "sandbox" else "production",
    )


def _from_env(kind: str) -> object:
    builders: dict[str, Callable[[], object]] = {
        "client": TradeSmart.from_env,
        "async-client": AsyncTradeSmart.from_env,
        "stream": TradeSmartStream.from_env,
        "async-stream": AsyncTradeSmartStream.from_env,
    }
    return builders[kind]()


KINDS = pytest.mark.parametrize("kind", ["client", "async-client", "stream", "async-stream"])


@KINDS
def test_sandbox_by_variable_missing_values_says_so(
    kind: str, default_folder: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("TRADESMART_ENVIRONMENT", "sandbox")
    with pytest.raises(ConfigurationError) as caught:
        _from_env(kind)
    message = str(caught.value)
    assert message.startswith("TRADESMART_SANDBOX_CLIENT_ID is not set")
    assert message.endswith(" " + VARIABLE_NOTE)


@KINDS
def test_sandbox_by_variable_token_without_client_id_says_so(
    kind: str, default_folder: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("TRADESMART_ENVIRONMENT", "sandbox")
    monkeypatch.setenv("TRADESMART_SANDBOX_ACCESS_TOKEN", "sandbox-token-1")
    with pytest.raises(ConfigurationError) as caught:
        _from_env(kind)
    assert str(caught.value).endswith(" " + VARIABLE_NOTE)


@KINDS
def test_sandbox_by_variable_expired_login_says_so(
    kind: str, default_folder: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _write_login(default_folder / "sandbox-token.json", environment="sandbox", expired=True)
    monkeypatch.setenv("TRADESMART_ENVIRONMENT", "sandbox")
    with pytest.raises(AuthenticationError) as caught:
        _from_env(kind)
    message = str(caught.value)
    assert "expired at" in message
    assert message.endswith(" " + VARIABLE_NOTE)


@KINDS
def test_sandbox_by_config_gets_no_variable_note(kind: str, default_folder: Path) -> None:
    builders: dict[str, Callable[[], object]] = {
        "client": lambda: TradeSmart.from_env(config=ClientConfig(environment="sandbox")),
        "async-client": lambda: AsyncTradeSmart.from_env(
            config=ClientConfig(environment="sandbox")
        ),
        "stream": lambda: TradeSmartStream.from_env(config=ClientConfig(environment="sandbox")),
        "async-stream": lambda: AsyncTradeSmartStream.from_env(
            config=ClientConfig(environment="sandbox")
        ),
    }
    with pytest.raises(ConfigurationError) as caught:
        builders[kind]()
    assert "TRADESMART_ENVIRONMENT" not in str(caught.value)


@CLIENTS
def test_sandbox_by_config_and_matching_variable_gets_no_variable_note(
    cls: Client, default_folder: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("TRADESMART_ENVIRONMENT", "sandbox")
    with pytest.raises(ConfigurationError) as caught:
        cls.from_env(config=ClientConfig(environment="sandbox"))
    assert VARIABLE_NOTE not in str(caught.value)


@KINDS
def test_production_without_a_login_points_at_an_existing_sandbox_login(
    kind: str, default_folder: Path
) -> None:
    sandbox = default_folder / "sandbox-token.json"
    _write_login(sandbox, environment="sandbox")
    with pytest.raises(ConfigurationError) as caught:
        _from_env(kind)
    message = str(caught.value)
    assert message.startswith("TRADESMART_CLIENT_ID is not set and there is no saved login at ")
    assert message.endswith(sandbox_login_note(sandbox))
    assert "TRADESMART_SANDBOX" not in message and "--sandbox" not in message


@CLIENTS
def test_production_client_id_without_a_token_points_at_an_existing_sandbox_login(
    cls: Client, default_folder: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    sandbox = default_folder / "sandbox-token.json"
    sandbox.parent.mkdir(parents=True)
    sandbox.write_text("not even json", encoding="utf-8")  # existence only: never read
    monkeypatch.setenv("TRADESMART_CLIENT_ID", "PRODID1")
    with pytest.raises(ConfigurationError) as caught:
        cls.from_env()
    message = str(caught.value)
    assert message.startswith("No access token: TRADESMART_ACCESS_TOKEN is not set and there is")
    assert message.endswith(sandbox_login_note(sandbox))


@CLIENTS
def test_production_without_a_sandbox_login_gets_no_note(cls: Client, default_folder: Path) -> None:
    with pytest.raises(ConfigurationError) as caught:
        cls.from_env()
    assert "sandbox" not in str(caught.value)


@CLIENTS
def test_production_ignores_a_sandbox_login_named_by_the_sandbox_variable(
    cls: Client, default_folder: Path, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    named = tmp_path / "elsewhere" / "sandbox-token.json"
    _write_login(named, environment="sandbox")
    monkeypatch.setenv("TRADESMART_SANDBOX_TOKEN_FILE", str(named))
    with pytest.raises(ConfigurationError) as caught:
        cls.from_env()
    assert "sandbox" not in str(caught.value)


@CLIENTS
def test_production_with_an_unusable_production_login_gets_no_sandbox_note(
    cls: Client, default_folder: Path
) -> None:
    _write_login(default_folder / "sandbox-token.json", environment="sandbox")
    production = default_folder / "token.json"
    production.write_text("{not json", encoding="utf-8")
    production.chmod(0o600)
    with pytest.raises(ConfigurationError) as caught:
        cls.from_env()
    assert "a sandbox login exists" not in str(caught.value)


# ----------------------------------------------------------------------------- one login hint


@KINDS
def test_wrong_environment_login_names_the_login_command_once(
    kind: str, default_folder: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    copy = default_folder / "sandbox-token.json"
    _write_login(copy, environment="production")
    monkeypatch.setenv("TRADESMART_ENVIRONMENT", "sandbox")
    with pytest.raises(ConfigurationError) as caught:
        _from_env(kind)
    message = str(caught.value)
    assert message == (
        f"TRADESMART_SANDBOX_CLIENT_ID is not set and the saved login at {copy} is for "
        f"production; log in with: python -m tradesmart login --sandbox {VARIABLE_NOTE}"
    )


@CLIENTS
def test_wrong_environment_login_with_client_id_names_the_login_command_once(
    cls: Client, default_folder: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _write_login(default_folder / "token.json", environment="sandbox")
    monkeypatch.setenv("TRADESMART_CLIENT_ID", "PRODID1")
    with pytest.raises(ConfigurationError) as caught:
        cls.from_env()
    message = str(caught.value)
    assert message.count("python -m tradesmart login") == 1
    assert message.endswith("is for the sandbox; log in with: python -m tradesmart login")


# ----------------------------------------------------------------------------- stream from client


@STREAMS
@pytest.mark.parametrize(
    ("client_env", "config_env"), [("sandbox", "production"), ("production", "sandbox")]
)
def test_stream_from_client_refusal_names_the_fix(
    stream_cls: type[TradeSmartStream] | type[AsyncTradeSmartStream],
    client_env: Any,
    config_env: Any,
) -> None:
    client = TradeSmart("X", access_token="tok", config=ClientConfig(environment=client_env))
    with pytest.raises(ConfigurationError) as caught:
        stream_cls.from_client(client, config=ClientConfig(environment=config_env))
    assert str(caught.value) == (
        f"the config's environment '{config_env}' differs from the client's '{client_env}'; "
        "leave environment unset in the stream's config (or pass no config) and the stream "
        "takes the client's"
    )


def test_guidance_texts_are_ascii() -> None:
    for text in (VARIABLE_NOTE, warning_text("base_url"), sandbox_login_note(Path("/x"))):
        assert text.isascii()
    assert json.dumps(VARIABLE_NOTE)


# ------------------------------------------ production by config, the delayed error, a bad value


def sandbox_login_note_in_config(path: Path) -> str:
    return (
        f" (a sandbox login exists at {path}; for the sandbox set environment sandbox in the "
        "config)"
    )


@KINDS
def test_production_by_config_points_at_the_sandbox_login_without_the_variable(
    kind: str, default_folder: Path
) -> None:
    # TRADESMART_ENVIRONMENT=sandbox would conflict with the config's 'production'.
    sandbox = default_folder / "sandbox-token.json"
    _write_login(sandbox, environment="sandbox")
    config = ClientConfig(environment="production")
    builders: dict[str, Callable[[], object]] = {
        "client": lambda: TradeSmart.from_env(config=config),
        "async-client": lambda: AsyncTradeSmart.from_env(config=config),
        "stream": lambda: TradeSmartStream.from_env(config=config),
        "async-stream": lambda: AsyncTradeSmartStream.from_env(config=config),
    }
    with pytest.raises(ConfigurationError) as caught:
        builders[kind]()
    assert str(caught.value).endswith(sandbox_login_note_in_config(sandbox))


@CLIENTS
async def test_delayed_error_names_the_login_command_once_and_the_variable_note(
    cls: Client, default_folder: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # With an app key from_env() builds a client without a token; the first call then says why,
    # with the variable note at the very end and the login command only once.
    copy = default_folder / "sandbox-token.json"
    _write_login(copy, environment="production")
    monkeypatch.setenv("TRADESMART_ENVIRONMENT", "sandbox")
    monkeypatch.setenv("TRADESMART_SANDBOX_CLIENT_ID", "TEST123")
    monkeypatch.setenv("TRADESMART_SANDBOX_APP_KEY", "synthetic-app-key")
    client = cls.from_env()
    with pytest.raises(AuthenticationError) as caught:
        await _call(client, "margins")
    assert str(caught.value) == (
        f"No access token set: the saved login at {copy} is for production; log in with: "
        f"python -m tradesmart login --sandbox or call generate_session() {VARIABLE_NOTE}"
    )


@CLIENTS
async def test_delayed_error_expired_login_keeps_the_hint_and_ends_with_the_note(
    cls: Client, default_folder: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    saved = default_folder / "sandbox-token.json"
    _write_login(saved, environment="sandbox", expired=True)
    monkeypatch.setenv("TRADESMART_ENVIRONMENT", "sandbox")
    monkeypatch.setenv("TRADESMART_SANDBOX_APP_KEY", "synthetic-app-key")
    client = cls.from_env()
    with pytest.raises(AuthenticationError) as caught:
        await _call(client, "margins")
    message = str(caught.value)
    assert message.startswith(f"No access token set: the saved login at {saved} expired at ")
    assert message.endswith(
        "; run `python -m tradesmart login --sandbox` or call generate_session() " + VARIABLE_NOTE
    )
    assert message.count("python -m tradesmart login") == 1


@CLIENTS
@pytest.mark.parametrize("by_config", [False, True])
async def test_delayed_error_points_at_the_sandbox_login(
    cls: Client, by_config: bool, default_folder: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    sandbox = default_folder / "sandbox-token.json"
    _write_login(sandbox, environment="sandbox")
    monkeypatch.setenv("TRADESMART_CLIENT_ID", "PRODID1")
    monkeypatch.setenv("TRADESMART_APP_KEY", "synthetic-app-key")
    client = cls.from_env(config=ClientConfig(environment="production") if by_config else None)
    with pytest.raises(AuthenticationError) as caught:
        await _call(client, "margins")
    note = sandbox_login_note_in_config(sandbox) if by_config else sandbox_login_note(sandbox)
    assert str(caught.value) == (
        f"No access token set: there is no saved login at {default_folder / 'token.json'}; "
        f"run `python -m tradesmart login` or call generate_session(){note}"
    )


@STREAMS
def test_stream_from_client_refuses_an_invalid_environment_value_first(
    stream_cls: type[TradeSmartStream] | type[AsyncTradeSmartStream],
) -> None:
    # An invalid value is the bad-value error, never reported as a mismatch.
    client = TradeSmart("X", access_token="tok", config=ClientConfig(environment="sandbox"))
    with pytest.raises(ConfigurationError) as caught:
        stream_cls.from_client(client, config=ClientConfig(environment="Sandbox"))  # type: ignore[arg-type]
    assert str(caught.value) == "environment must be 'production' or 'sandbox'"


# ----------------------------------------------------------------------------- no home folder


@pytest.fixture
def no_home(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> list[int]:
    """A machine without a usable home folder: ``Path.home()`` raises (as for a container uid
    with no passwd entry), no per-user folder variable is set, and ``TRADESMART_TOKEN_FILE``
    names a missing file. Returns the list of ``Path.home()`` calls (one entry per call)."""
    calls: list[int] = []

    def home() -> Path:
        calls.append(1)
        raise RuntimeError("Could not determine home directory.")

    monkeypatch.setattr(_token_store, "_os_name", lambda: "posix")
    monkeypatch.setattr(Path, "home", staticmethod(home))
    monkeypatch.delenv("XDG_CONFIG_HOME", raising=False)
    monkeypatch.delenv("APPDATA", raising=False)
    monkeypatch.delenv("TRADESMART_SANDBOX_TOKEN_FILE", raising=False)
    monkeypatch.setenv("TRADESMART_TOKEN_FILE", str(tmp_path / "none.json"))
    for name in ("TRADESMART_ACCESS_TOKEN", "TRADESMART_APP_KEY", "TRADESMART_SECRET_KEY"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("TRADESMART_CLIENT_ID", "PRODID1")
    return calls


@KINDS
def test_production_without_a_home_folder_gets_the_plain_error(
    kind: str, no_home: list[int], tmp_path: Path
) -> None:
    # The sandbox pointer needs the home folder; without one it is left out, never a crash.
    with pytest.raises(ConfigurationError) as caught:
        _from_env(kind)
    assert str(caught.value) == (
        "No access token: TRADESMART_ACCESS_TOKEN is not set and there is no saved login at "
        f"{tmp_path / 'none.json'}; run `python -m tradesmart login`"
    )


@CLIENTS
async def test_production_app_key_client_without_a_home_folder_builds_and_says_why_later(
    cls: Client, no_home: list[int], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("TRADESMART_APP_KEY", "synthetic-app-key")
    monkeypatch.setenv("TRADESMART_SECRET_KEY", "synthetic-secret-key")
    client = cls.from_env()
    assert no_home == []  # a client that builds never looks for the home folder
    with pytest.raises(AuthenticationError) as caught:
        await _call(client, "margins")
    assert str(caught.value) == (
        f"No access token set: there is no saved login at {tmp_path / 'none.json'}; "
        "run `python -m tradesmart login` or call generate_session()"
    )
