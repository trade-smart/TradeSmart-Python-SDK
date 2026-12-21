"""The environment switch (spec 6.8): ``ClientConfig.environment``, ``TRADESMART_ENVIRONMENT``,
the sandbox addresses and variables, and the INFO line.

All values are synthetic. The sandbox host is never written on its own (it is derived from the
published constants).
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

import pytest

from tradesmart import (
    SANDBOX_AUTHORIZE_URL,
    SANDBOX_BASE_URL,
    SANDBOX_SCRIPT_MASTER_BASE_URL,
    SANDBOX_WS_URL,
    AccessToken,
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
PRODUCTION = ClientConfig()
URL_FIELDS = ("base_url", "ws_url", "authorize_url", "script_master_base_url")

PRODUCTION_VARIABLES = {
    "TRADESMART_CLIENT_ID": "PRODID1",
    "TRADESMART_ACCESS_TOKEN": "production-token-1",
    "TRADESMART_APP_KEY": "production-app-key-1",
    "TRADESMART_SECRET_KEY": "production-secret-1",
}
SANDBOX_VARIABLES = {
    "TRADESMART_SANDBOX_CLIENT_ID": "SANDID1",
    "TRADESMART_SANDBOX_ACCESS_TOKEN": "sandbox-token-1",
    "TRADESMART_SANDBOX_APP_KEY": "sandbox-app-key-1",
    "TRADESMART_SANDBOX_SECRET_KEY": "sandbox-secret-1",
}

Client = type[TradeSmart] | type[AsyncTradeSmart]
CLIENTS = pytest.mark.parametrize("cls", [TradeSmart, AsyncTradeSmart])
STREAMS = pytest.mark.parametrize("stream_cls", [TradeSmartStream, AsyncTradeSmartStream])


@pytest.fixture(autouse=True)
def _clean_variables(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """No environment variable of either environment leaks in; token files in empty folders."""
    for name in (*PRODUCTION_VARIABLES, *SANDBOX_VARIABLES, "TRADESMART_ENVIRONMENT"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("TRADESMART_TOKEN_FILE", str(tmp_path / "prod" / "token.json"))
    monkeypatch.setenv(
        "TRADESMART_SANDBOX_TOKEN_FILE", str(tmp_path / "sand" / "sandbox-token.json")
    )


def _token(text: str = "saved-token-1") -> AccessToken:
    issued = datetime.now(IST) - timedelta(minutes=1)
    return AccessToken.model_validate(
        {"access_token": text, "issued_at": issued, "expires_at": next_expiry(issued)}
    )


def _secret(token: object) -> str:
    if isinstance(token, AccessToken):
        return token.access_token.get_secret_value()
    assert isinstance(token, str)
    return token


def _addresses(config: ClientConfig) -> tuple[str, ...]:
    return tuple(getattr(config, name) for name in URL_FIELDS)


# ----------------------------------------------------------------------------- the setting


@CLIENTS
def test_default_not_set_resolves_production(cls: Client) -> None:
    assert ClientConfig().environment is None
    client = cls("X")
    assert client.environment == "production"
    assert client.config.environment == "production"
    assert _addresses(client.config) == _addresses(PRODUCTION)
    assert repr(client) == f"{cls.__name__}(client_id='X', environment='production')"


@CLIENTS
def test_sandbox_replaces_defaults(cls: Client) -> None:
    client = cls("X", config=ClientConfig(environment="sandbox"))
    assert client.environment == "sandbox"
    assert client.config.base_url == SANDBOX_BASE_URL
    assert client.config.ws_url == SANDBOX_WS_URL
    assert client.config.authorize_url == SANDBOX_AUTHORIZE_URL
    assert client.config.script_master_base_url == "https://v2api.tradesmartonline.in"
    assert PRODUCTION.script_master_base_url == SANDBOX_SCRIPT_MASTER_BASE_URL
    assert repr(client) == f"{cls.__name__}(client_id='X', environment='sandbox')"


def test_sandbox_constants_are_the_published_addresses() -> None:
    assert SANDBOX_BASE_URL.endswith("/NorenWClientAPIV2")
    assert SANDBOX_WS_URL.endswith("/NorenWSAPIExtra/")
    assert SANDBOX_AUTHORIZE_URL.endswith("/OAuthlogin/authorize/oauth")
    for url in (SANDBOX_BASE_URL, SANDBOX_WS_URL, SANDBOX_AUTHORIZE_URL):
        assert urlsplit(url).hostname == SANDBOX_HOST
    assert SANDBOX_HOST != _environments.PRODUCTION_HOST


def test_plain_config_keeps_production_defaults() -> None:
    config = ClientConfig(environment="sandbox")
    assert _addresses(config) == _addresses(PRODUCTION)  # replacement happens in resolve()


@CLIENTS
def test_sandbox_keeps_hand_set_proxy(cls: Client) -> None:
    config = ClientConfig(environment="sandbox", base_url="https://proxy.example/api")
    client = cls("X", config=config)
    assert client.config.base_url == "https://proxy.example/api"
    assert client.config.ws_url == SANDBOX_WS_URL


def test_trailing_slash_of_production_base_url_counts_as_left_at_default() -> None:
    config = ClientConfig(environment="sandbox", base_url=PRODUCTION.base_url + "/")
    assert TradeSmart("X", config=config).config.base_url == SANDBOX_BASE_URL


@CLIENTS
@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("ws_url", "wss://V2API.tradesmartonline.in/x/"),
        ("base_url", "https://v2api.tradesmartonline.in/NorenWClientAPIv2/x"),
        ("base_url", "https://v2api.tradesmartonline.in./NorenWClientAPIv2"),
        ("authorize_url", "https://v2api.tradesmartonline.in:443/OAuthlogin/authorize/oauth/"),
        ("ws_url", "wss://user@v2api.tradesmartonline.in/NorenWSAPI"),
    ],
)
def test_sandbox_refuses_production_host(cls: Client, field: str, value: str) -> None:
    with pytest.raises(ConfigurationError) as caught:
        cls("X", config=ClientConfig(environment="sandbox", **{field: value}))
    assert str(caught.value) == f"environment 'sandbox' cannot use the production host in {field}"


# U+3002, U+FF0E and U+FF61: full stops that IDNA (httpx, the socket codec) turn into "."
UNICODE_FULL_STOPS = ("。", "．", "｡")
_PRODUCTION_PATHS = {
    "base_url": "https://v2api{dot}tradesmartonline.in/NorenWClientAPIv2",
    "ws_url": "wss://v2api{dot}tradesmartonline.in/NorenWSAPI/",
    "authorize_url": "https://v2api{dot}tradesmartonline.in/OAuthlogin/authorize/oauth",
}


@CLIENTS
@pytest.mark.parametrize("dot", UNICODE_FULL_STOPS)
@pytest.mark.parametrize("field", list(_PRODUCTION_PATHS))
def test_sandbox_refuses_unicode_full_stop_host(cls: Client, field: str, dot: str) -> None:
    value = _PRODUCTION_PATHS[field].format(dot=dot)
    with pytest.raises(ConfigurationError) as caught:
        cls("X", config=ClientConfig(environment="sandbox", **{field: value}))
    assert str(caught.value) == f"environment 'sandbox' cannot use a non-ASCII host in {field}"


@STREAMS
def test_stream_refuses_unicode_full_stop_host(
    stream_cls: type[TradeSmartStream] | type[AsyncTradeSmartStream],
) -> None:
    config = ClientConfig(environment="sandbox", ws_url="wss://v2api．tradesmartonline.in/x/")
    with pytest.raises(ConfigurationError) as caught:
        stream_cls("X", "tok", config=config)
    assert str(caught.value) == "environment 'sandbox' cannot use a non-ASCII host in ws_url"


@pytest.mark.parametrize("field", list(_PRODUCTION_PATHS))
def test_sandbox_refuses_a_non_ascii_proxy_host(field: str) -> None:
    scheme = "wss" if field == "ws_url" else "https"
    config = ClientConfig(environment="sandbox", **{field: f"{scheme}://prøxy.example/api"})
    with pytest.raises(ConfigurationError) as caught:
        TradeSmart("X", config=config)
    assert str(caught.value) == f"environment 'sandbox' cannot use a non-ASCII host in {field}"


def test_non_ascii_host_that_urlsplit_refuses_is_still_refused() -> None:
    # U+FF0F (fullwidth solidus) normalises to "/": urlsplit raises, the raw host is judged.
    config = ClientConfig(environment="sandbox", base_url="https://v2api／x.example/api")
    with pytest.raises(ConfigurationError) as caught:
        TradeSmart("X", config=config)
    assert str(caught.value) == "environment 'sandbox' cannot use a non-ASCII host in base_url"


def test_ascii_url_that_urlsplit_refuses_is_not_judged() -> None:
    config = ClientConfig(environment="sandbox", base_url="https://[::1/api")
    assert TradeSmart("X", config=config).config.base_url == "https://[::1/api"


def test_non_ascii_check_comes_before_the_production_host_check() -> None:
    config = ClientConfig(
        environment="sandbox",
        base_url="https://v2api.tradesmartonline.in/other",
        ws_url="wss://v2api。tradesmartonline.in/x/",
    )
    with pytest.raises(ConfigurationError) as caught:
        TradeSmart("X", config=config)
    assert "non-ASCII host in" in str(caught.value)


def test_non_ascii_host_stays_allowed_in_production() -> None:
    config = ClientConfig(base_url="https://prøxy.example/api")
    assert TradeSmart("X", config=config).environment == "production"


def test_non_ascii_outside_the_host_is_not_judged() -> None:
    config = ClientConfig(environment="sandbox", base_url="https://proxy.example/ápi")
    assert TradeSmart("X", config=config).config.base_url == "https://proxy.example/ápi"


def _scheme(field: str) -> str:
    return "wss" if field == "ws_url" else "https"


@CLIENTS
@pytest.mark.parametrize("field", list(_PRODUCTION_PATHS))
def test_sandbox_refuses_kelvin_sign_host(cls: Client, field: str) -> None:
    # U+212A lower-cases to an ASCII "k"; the raw host is tested before any lower-casing.
    config = ClientConfig(environment="sandbox", **{field: f"{_scheme(field)}://proKy.example/x"})
    with pytest.raises(ConfigurationError) as caught:
        cls("X", config=config)
    assert str(caught.value) == f"environment 'sandbox' cannot use a non-ASCII host in {field}"


# A browser decodes these to the production host; in the sandbox a "%" or "\" anywhere in the
# authority (between the first "//" and the next "/", "?" or "#") is refused.
_ENCODED_HOSTS = (
    "{scheme}://v2api%2Etradesmartonline.in/x",
    "{scheme}://v2api.tradesmartonline.in\\@x.example/x",
    "{scheme}://proxy%2Dsandbox.example/x",
    "{scheme}://user%40@proxy.example/x",
    "{scheme}://proxy.example\\x/y",
)


@CLIENTS
@pytest.mark.parametrize("template", _ENCODED_HOSTS)
@pytest.mark.parametrize("field", list(_PRODUCTION_PATHS))
def test_sandbox_refuses_an_encoded_host(cls: Client, field: str, template: str) -> None:
    value = template.format(scheme=_scheme(field))
    with pytest.raises(ConfigurationError) as caught:
        cls("X", config=ClientConfig(environment="sandbox", **{field: value}))
    assert str(caught.value) == f"environment 'sandbox' cannot use an encoded host in {field}"


@STREAMS
def test_stream_refuses_an_encoded_host(
    stream_cls: type[TradeSmartStream] | type[AsyncTradeSmartStream],
) -> None:
    config = ClientConfig(environment="sandbox", ws_url="wss://v2api%2Etradesmartonline.in/x/")
    with pytest.raises(ConfigurationError) as caught:
        stream_cls("X", "tok", config=config)
    assert str(caught.value) == "environment 'sandbox' cannot use an encoded host in ws_url"


def test_non_ascii_test_comes_before_the_encoded_host_test() -> None:
    config = ClientConfig(
        environment="sandbox",
        base_url="https://v2api%2Etradesmartonline.in/x",
        ws_url="wss://v2api。tradesmartonline.in/x/",
    )
    with pytest.raises(ConfigurationError) as caught:
        TradeSmart("X", config=config)
    assert str(caught.value) == "environment 'sandbox' cannot use a non-ASCII host in ws_url"


def test_encoded_host_test_comes_before_the_production_host_test() -> None:
    config = ClientConfig(
        environment="sandbox",
        base_url="https://v2api.tradesmartonline.in/other",
        authorize_url="https://v2api%2Etradesmartonline.in/x",
    )
    with pytest.raises(ConfigurationError) as caught:
        TradeSmart("X", config=config)
    assert str(caught.value) == "environment 'sandbox' cannot use an encoded host in authorize_url"


def test_percent_outside_the_authority_is_not_judged() -> None:
    config = ClientConfig(environment="sandbox", base_url="https://proxy.example/a%20b?c=%2E#%25")
    assert TradeSmart("X", config=config).config.base_url == "https://proxy.example/a%20b?c=%2E#%25"
    production_path = ClientConfig(
        environment="sandbox", base_url="https://v2api.tradesmartonline.in/a%2Eb"
    )
    with pytest.raises(ConfigurationError) as caught:
        TradeSmart("X", config=production_path)
    assert str(caught.value) == "environment 'sandbox' cannot use the production host in base_url"


def test_encoded_host_stays_allowed_in_production() -> None:
    config = ClientConfig(base_url="https://proxy%2Dx.example/api")
    assert TradeSmart("X", config=config).environment == "production"


def test_encoded_host_test_skips_the_script_master() -> None:
    config = ClientConfig(environment="sandbox", script_master_base_url="https://proxy%2Dx.example")
    assert TradeSmart("X", config=config).config.script_master_base_url == (
        "https://proxy%2Dx.example"
    )


@pytest.mark.parametrize("value", ["ſandbox", "productıon", "SANDBOX​"])
def test_variable_non_ascii_lookalike_refused(monkeypatch: pytest.MonkeyPatch, value: str) -> None:
    monkeypatch.setenv("TRADESMART_ENVIRONMENT", value)
    with pytest.raises(ConfigurationError) as caught:
        _environments.selected_by_variable()
    assert str(caught.value) == "TRADESMART_ENVIRONMENT must be 'production' or 'sandbox'"


def test_production_host_check_is_on_the_host_only() -> None:
    config = ClientConfig(
        environment="sandbox", base_url="https://v2api.tradesmartonline.in.example/api"
    )
    assert TradeSmart("X", config=config).config.base_url.startswith("https://v2api.")


def test_script_master_production_host_is_allowed_in_sandbox() -> None:
    config = ClientConfig(
        environment="sandbox", script_master_base_url="https://v2api.tradesmartonline.in/"
    )
    assert TradeSmart("X", config=config).environment == "sandbox"


def test_sandbox_addresses_by_hand_stay_production() -> None:
    config = ClientConfig(
        base_url=SANDBOX_BASE_URL, ws_url=SANDBOX_WS_URL, authorize_url=SANDBOX_AUTHORIZE_URL
    )
    client = TradeSmart("X", config=config)
    assert client.environment == "production"
    assert client.config.base_url == SANDBOX_BASE_URL


@pytest.mark.parametrize("value", ["uat", "Sandbox", " sandbox", "prod", "", True, 1])
def test_bad_value_refused(value: object) -> None:
    with pytest.raises(ConfigurationError) as caught:
        ClientConfig(environment=value)  # type: ignore[arg-type]
    assert str(caught.value) == "environment must be 'production' or 'sandbox'"


@CLIENTS
def test_constructor_ignores_variable(cls: Client, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("TRADESMART_ENVIRONMENT", "sandbox")
    assert cls("X").environment == "production"
    monkeypatch.setenv("TRADESMART_ENVIRONMENT", "uat")  # not even validated
    assert cls("X").environment == "production"


# ----------------------------------------------------------------------------- from_env


@CLIENTS
def test_from_env_variable_selects_sandbox(cls: Client, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("TRADESMART_ENVIRONMENT", " Sandbox ")
    monkeypatch.setenv("TRADESMART_SANDBOX_CLIENT_ID", "SANDID1")
    monkeypatch.setenv("TRADESMART_SANDBOX_ACCESS_TOKEN", "sandbox-token-1")
    client = cls.from_env()
    assert client.environment == "sandbox"
    assert client.config.base_url == SANDBOX_BASE_URL
    assert client.client_id == "SANDID1"


@CLIENTS
@pytest.mark.parametrize("value", ["uat", "sandbox1", "prod"])
def test_from_env_bad_variable_refused(
    cls: Client, monkeypatch: pytest.MonkeyPatch, value: str
) -> None:
    monkeypatch.setenv("TRADESMART_ENVIRONMENT", value)
    monkeypatch.setenv("TRADESMART_CLIENT_ID", "PRODID1")
    monkeypatch.setenv("TRADESMART_ACCESS_TOKEN", "production-token-1")
    with pytest.raises(ConfigurationError) as caught:
        cls.from_env()
    assert str(caught.value) == "TRADESMART_ENVIRONMENT must be 'production' or 'sandbox'"


@CLIENTS
def test_bad_variable_refused_even_when_the_config_sets_the_environment(
    cls: Client, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("TRADESMART_ENVIRONMENT", "uat")
    monkeypatch.setenv("TRADESMART_CLIENT_ID", "PRODID1")
    monkeypatch.setenv("TRADESMART_ACCESS_TOKEN", "production-token-1")
    with pytest.raises(ConfigurationError) as caught:
        cls.from_env(config=ClientConfig(environment="production"))
    assert str(caught.value) == "TRADESMART_ENVIRONMENT must be 'production' or 'sandbox'"


@CLIENTS
def test_blank_variable_is_unset(cls: Client, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("TRADESMART_ENVIRONMENT", "  ")
    monkeypatch.setenv("TRADESMART_CLIENT_ID", "PRODID1")
    monkeypatch.setenv("TRADESMART_ACCESS_TOKEN", "production-token-1")
    assert cls.from_env().environment == "production"


@CLIENTS
@pytest.mark.parametrize(
    ("variable", "config_value"), [(" SANDBOX ", "production"), ("Production", "sandbox")]
)
def test_variable_conflicts_with_config(
    cls: Client, monkeypatch: pytest.MonkeyPatch, variable: str, config_value: Any
) -> None:
    monkeypatch.setenv("TRADESMART_ENVIRONMENT", variable)
    monkeypatch.setenv("TRADESMART_CLIENT_ID", "PRODID1")
    monkeypatch.setenv("TRADESMART_ACCESS_TOKEN", "production-token-1")
    with pytest.raises(ConfigurationError) as caught:
        cls.from_env(config=ClientConfig(environment=config_value))
    assert str(caught.value) == (
        f"TRADESMART_ENVIRONMENT={variable.strip().lower()} conflicts with the config's "
        f"environment '{config_value}'; remove one"
    )


@CLIENTS
def test_variable_matching_config_is_fine(cls: Client, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("TRADESMART_ENVIRONMENT", "sandbox")
    monkeypatch.setenv("TRADESMART_SANDBOX_CLIENT_ID", "SANDID1")
    monkeypatch.setenv("TRADESMART_SANDBOX_ACCESS_TOKEN", "sandbox-token-1")
    assert cls.from_env(config=ClientConfig(environment="sandbox")).environment == "sandbox"


@CLIENTS
def test_config_not_set_takes_variable(cls: Client, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("TRADESMART_ENVIRONMENT", "sandbox")
    monkeypatch.setenv("TRADESMART_SANDBOX_CLIENT_ID", "SANDID1")
    monkeypatch.setenv("TRADESMART_SANDBOX_ACCESS_TOKEN", "sandbox-token-1")
    client = cls.from_env(config=ClientConfig(read_timeout=20))
    assert client.environment == "sandbox"
    assert client.config.read_timeout == 20
    assert client.config.ws_url == SANDBOX_WS_URL


@CLIENTS
def test_sandbox_ignores_production_variables(
    cls: Client, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    for name, value in {**PRODUCTION_VARIABLES, **SANDBOX_VARIABLES}.items():
        monkeypatch.setenv(name, value)
    # A production saved login in the production token file: never read in sandbox.
    _token_store.save("PRODID1", _token("production-saved-1"), tmp_path / "prod" / "token.json")
    monkeypatch.setenv("TRADESMART_ENVIRONMENT", "sandbox")
    client = cls.from_env()
    assert client.client_id == "SANDID1"
    assert _secret(client._creds.current_token()) == "sandbox-token-1"
    assert client._creds.require_keys() == ("sandbox-app-key-1", "sandbox-secret-1")
    assert client.config.base_url == SANDBOX_BASE_URL

    for name in SANDBOX_VARIABLES:
        monkeypatch.delenv(name)
    with pytest.raises(ConfigurationError) as caught:
        cls.from_env()
    message = str(caught.value)
    assert "TRADESMART_SANDBOX_CLIENT_ID" in message
    assert "python -m tradesmart login --sandbox" in message
    for name, value in PRODUCTION_VARIABLES.items():
        assert name not in message and value not in message
    assert "token.json" not in message.replace("sandbox-token.json", "")


@CLIENTS
def test_sandbox_uses_its_own_saved_login(
    cls: Client, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("TRADESMART_ENVIRONMENT", "sandbox")
    path = tmp_path / "sand" / "sandbox-token.json"
    _token_store.save("SANDID1", _token("sandbox-saved-1"), path, environment="sandbox")
    client = cls.from_env()
    assert client.client_id == "SANDID1"
    assert _secret(client._creds.current_token()) == "sandbox-saved-1"


@CLIENTS
def test_sandbox_access_token_needs_the_sandbox_client_id(
    cls: Client, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("TRADESMART_ENVIRONMENT", "sandbox")
    monkeypatch.setenv("TRADESMART_CLIENT_ID", "PRODID1")  # ignored in sandbox
    monkeypatch.setenv("TRADESMART_SANDBOX_ACCESS_TOKEN", "sandbox-token-1")
    with pytest.raises(ConfigurationError) as caught:
        cls.from_env()
    message = str(caught.value)
    assert message.startswith(
        "TRADESMART_SANDBOX_ACCESS_TOKEN is set but TRADESMART_SANDBOX_CLIENT_ID is not"
    )
    assert "python -m tradesmart login --sandbox" in message


@CLIENTS
def test_sandbox_without_token_names_the_sandbox_login(
    cls: Client, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("TRADESMART_ENVIRONMENT", "sandbox")
    monkeypatch.setenv("TRADESMART_SANDBOX_CLIENT_ID", "SANDID1")
    with pytest.raises(ConfigurationError) as caught:
        cls.from_env()
    message = str(caught.value)
    assert "TRADESMART_SANDBOX_ACCESS_TOKEN is not set" in message
    assert "sandbox-token.json" in message
    assert "python -m tradesmart login --sandbox" in message


@CLIENTS
def test_sandbox_missing_token_reason_names_the_sandbox_login(
    cls: Client, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("TRADESMART_ENVIRONMENT", "sandbox")
    monkeypatch.setenv("TRADESMART_SANDBOX_CLIENT_ID", "SANDID1")
    monkeypatch.setenv("TRADESMART_SANDBOX_APP_KEY", "sandbox-app-key-1")
    client = cls.from_env()
    with pytest.raises(AuthenticationError) as caught:
        client._creds.current_token()
    assert "python -m tradesmart login --sandbox" in str(caught.value)


@CLIENTS
def test_production_ignores_sandbox_variables(
    cls: Client, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    for name, value in {**PRODUCTION_VARIABLES, **SANDBOX_VARIABLES}.items():
        monkeypatch.setenv(name, value)
    client = cls.from_env()
    assert client.environment == "production"
    assert client.client_id == "PRODID1"
    assert _secret(client._creds.current_token()) == "production-token-1"
    assert client._creds.require_keys() == ("production-app-key-1", "production-secret-1")

    for name in PRODUCTION_VARIABLES:
        monkeypatch.delenv(name)
    _token_store.save(
        "SANDID1", _token(), tmp_path / "sand" / "sandbox-token.json", environment="sandbox"
    )
    with pytest.raises(ConfigurationError) as caught:
        cls.from_env()
    message = str(caught.value)
    assert "TRADESMART_CLIENT_ID is not set" in message
    assert "TRADESMART_SANDBOX" not in message and "--sandbox" not in message


@CLIENTS
def test_copied_production_file_refused_in_sandbox(
    cls: Client, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    production = tmp_path / "prod" / "token.json"
    _token_store.save("PRODID1", _token("production-saved-1"), production)
    copy = tmp_path / "sand" / "sandbox-token.json"
    copy.parent.mkdir(parents=True)
    copy.write_text(production.read_text(encoding="utf-8"), encoding="utf-8")
    copy.chmod(0o600)
    monkeypatch.setenv("TRADESMART_ENVIRONMENT", "sandbox")
    with pytest.raises(ConfigurationError) as caught:
        cls.from_env()
    assert (
        f"the saved login at {copy} is for production; log in with: "
        "python -m tradesmart login --sandbox"
    ) in str(caught.value)
    assert "production-saved-1" not in str(caught.value)


@CLIENTS
def test_sandbox_file_refused_in_production(
    cls: Client, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    path = tmp_path / "prod" / "token.json"
    _token_store.save("SANDID1", _token(), path, environment="sandbox")
    with pytest.raises(ConfigurationError) as caught:
        cls.from_env()
    assert (
        f"the saved login at {path} is for the sandbox; log in with: python -m tradesmart login"
    ) in str(caught.value)


# ----------------------------------------------------------------------------- streams


def _stream_url_and_token(stream: TradeSmartStream | AsyncTradeSmartStream) -> tuple[str, str]:
    inner = stream._stream if isinstance(stream, TradeSmartStream) else stream
    return inner._config.ws_url, inner._token.get_secret_value()


@CLIENTS
@STREAMS
def test_stream_from_sandbox_client_uses_sandbox_ws(
    cls: Client, stream_cls: type[TradeSmartStream] | type[AsyncTradeSmartStream]
) -> None:
    client = cls(
        "SANDID1", access_token="sandbox-token-1", config=ClientConfig(environment="sandbox")
    )
    stream = stream_cls.from_client(client)
    assert stream.environment == "sandbox"
    assert _stream_url_and_token(stream) == (SANDBOX_WS_URL, "sandbox-token-1")
    assert repr(stream) == (
        f"{stream_cls.__name__}(client_id='SANDID1', environment='sandbox', state=DISCONNECTED)"
    )


@STREAMS
def test_stream_from_client_resolves_a_passed_config_in_the_client_environment(
    stream_cls: type[TradeSmartStream] | type[AsyncTradeSmartStream],
) -> None:
    client = TradeSmart("SANDID1", access_token="tok", config=ClientConfig(environment="sandbox"))
    stream = stream_cls.from_client(client, config=ClientConfig(heartbeat_interval=3))
    assert stream.environment == "sandbox"
    assert _stream_url_and_token(stream)[0] == SANDBOX_WS_URL


@STREAMS
@pytest.mark.parametrize(
    ("client_env", "config_env"), [("sandbox", "production"), ("production", "sandbox")]
)
def test_stream_from_client_refuses_the_other_environment(
    stream_cls: type[TradeSmartStream] | type[AsyncTradeSmartStream],
    client_env: Any,
    config_env: Any,
) -> None:
    client = TradeSmart("SANDID1", access_token="tok", config=ClientConfig(environment=client_env))
    with pytest.raises(ConfigurationError):
        stream_cls.from_client(client, config=ClientConfig(environment=config_env))


@STREAMS
def test_stream_constructor_and_from_env_in_sandbox(
    stream_cls: type[TradeSmartStream] | type[AsyncTradeSmartStream],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    plain = stream_cls("X", "tok")
    assert plain.environment == "production"
    assert (
        repr(plain)
        == f"{stream_cls.__name__}(client_id='X', environment='production', state=DISCONNECTED)"
    )
    for name, value in {**PRODUCTION_VARIABLES, **SANDBOX_VARIABLES}.items():
        monkeypatch.setenv(name, value)
    monkeypatch.setenv("TRADESMART_ENVIRONMENT", "sandbox")
    stream = stream_cls.from_env()
    assert stream.environment == "sandbox"
    assert _stream_url_and_token(stream) == (SANDBOX_WS_URL, "sandbox-token-1")


@STREAMS
def test_stream_refuses_production_host_in_sandbox(
    stream_cls: type[TradeSmartStream] | type[AsyncTradeSmartStream],
) -> None:
    config = ClientConfig(
        environment="sandbox", ws_url="wss://v2api.tradesmartonline.in/NorenWSAPI/x"
    )
    with pytest.raises(ConfigurationError) as caught:
        stream_cls("X", "tok", config=config)
    assert str(caught.value) == "environment 'sandbox' cannot use the production host in ws_url"


# ----------------------------------------------------------------------------- reuse and logging


@CLIENTS
def test_resolved_config_reused_stays_sandbox(cls: Client) -> None:
    first = cls("X", config=ClientConfig(environment="sandbox"))
    reused = dataclasses.replace(first.config, read_timeout=20)
    second = cls("X", config=reused)
    assert second.environment == "sandbox"
    assert _addresses(second.config) == _addresses(first.config)
    assert second.config.read_timeout == 20


@CLIENTS
def test_reused_production_config_conflicts_with_sandbox_variable(
    cls: Client, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = cls("X").config  # resolved: environment 'production'
    monkeypatch.setenv("TRADESMART_ENVIRONMENT", "sandbox")
    with pytest.raises(ConfigurationError) as caught:
        cls.from_env(config=config)
    assert "conflicts with the config's environment 'production'" in str(caught.value)


def _sandbox_records(caplog: pytest.LogCaptureFixture) -> list[logging.LogRecord]:
    return [r for r in caplog.records if r.getMessage().startswith("sandbox environment")]


@pytest.mark.parametrize(
    "build",
    [
        lambda config: TradeSmart("X", config=config),
        lambda config: AsyncTradeSmart("X", config=config),
        lambda config: TradeSmartStream("X", "tok", config=config),
        lambda config: AsyncTradeSmartStream("X", "tok", config=config),
    ],
)
def test_info_line_once_in_sandbox(
    caplog: pytest.LogCaptureFixture, build: Callable[[ClientConfig], object]
) -> None:
    with caplog.at_level(logging.INFO, logger="tradesmart"):
        build(ClientConfig(environment="sandbox"))
    records = _sandbox_records(caplog)
    assert [r.getMessage() for r in records] == [f"sandbox environment: REST host {SANDBOX_HOST}"]
    assert records[0].name == "tradesmart" and records[0].levelno == logging.INFO
    caplog.clear()
    with caplog.at_level(logging.INFO, logger="tradesmart"):
        build(ClientConfig())
        build(ClientConfig(environment="production"))
    assert _sandbox_records(caplog) == []


@CLIENTS
def test_info_line_once_from_env(
    cls: Client, caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    for name, value in SANDBOX_VARIABLES.items():
        monkeypatch.setenv(name, value)
    monkeypatch.setenv("TRADESMART_ENVIRONMENT", "sandbox")
    with caplog.at_level(logging.INFO, logger="tradesmart"):
        cls.from_env()
        TradeSmartStream.from_env()
    assert len(_sandbox_records(caplog)) == 2  # one per object built


def test_info_line_host_has_no_port(caplog: pytest.LogCaptureFixture) -> None:
    config = ClientConfig(environment="sandbox", base_url="https://Proxy.Example:8443/api")
    with caplog.at_level(logging.INFO, logger="tradesmart"):
        TradeSmart("X", config=config)
    assert [r.getMessage() for r in _sandbox_records(caplog)] == [
        "sandbox environment: REST host proxy.example"
    ]


# ----------------------------------------------------------------------------- internal helpers


def test_variables_per_environment() -> None:
    assert _environments.VARIABLES["production"] == _environments.EnvVariables(
        "TRADESMART_CLIENT_ID",
        "TRADESMART_ACCESS_TOKEN",
        "TRADESMART_APP_KEY",
        "TRADESMART_SECRET_KEY",
        "TRADESMART_TOKEN_FILE",
    )
    assert _environments.VARIABLES["sandbox"] == _environments.EnvVariables(
        "TRADESMART_SANDBOX_CLIENT_ID",
        "TRADESMART_SANDBOX_ACCESS_TOKEN",
        "TRADESMART_SANDBOX_APP_KEY",
        "TRADESMART_SANDBOX_SECRET_KEY",
        "TRADESMART_SANDBOX_TOKEN_FILE",
    )


def test_login_command() -> None:
    assert _environments.login_command("production") == "python -m tradesmart login"
    assert _environments.login_command("sandbox") == "python -m tradesmart login --sandbox"


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        (None, None),
        ("", None),
        ("  ", None),
        ("sandbox", "sandbox"),
        (" PRODUCTION\n", "production"),
    ],
)
def test_selected_by_variable(
    monkeypatch: pytest.MonkeyPatch, value: str | None, expected: str | None
) -> None:
    if value is not None:
        monkeypatch.setenv("TRADESMART_ENVIRONMENT", value)
    assert _environments.selected_by_variable() == expected


def test_resolve_is_idempotent() -> None:
    resolved = _environments.resolve(ClientConfig(environment="sandbox"), from_env=False)
    assert _environments.resolve(resolved, from_env=False) is resolved


def test_refusal_texts() -> None:
    path = Path("/x/token.json")
    arg = "'/x/token.json'"
    assert _environments.save_refusal(path, "sandbox", path_arg=arg) == (
        f"{path} holds a sandbox login; use another --token-file, or remove it with: "
        f"python -m tradesmart logout --sandbox --token-file {arg}"
    )
    assert _environments.save_refusal(path, "production", path_arg=arg, variable_set=True) == (
        f"{path} holds a production login; use another --token-file, or remove it with: "
        f"python -m tradesmart logout --token-file {arg} (unset TRADESMART_ENVIRONMENT first)"
    )
    assert _environments.logout_refusal(path, "sandbox", path_arg=arg) == (
        f"{path} holds a sandbox login; not removed; remove it with: "
        f"python -m tradesmart logout --sandbox --token-file {arg}"
    )
    assert _environments.logout_refusal(path, "production", path_arg=arg, variable_set=True) == (
        f"{path} holds a production login; not removed; remove it with: "
        f"python -m tradesmart logout --token-file {arg} (unset TRADESMART_ENVIRONMENT first)"
    )


def test_logout_command() -> None:
    assert _environments.logout_command("production") == "python -m tradesmart logout"
    assert _environments.logout_command("sandbox") == "python -m tradesmart logout --sandbox"


def test_public_names() -> None:
    import tradesmart

    for name in (
        "SANDBOX_BASE_URL",
        "SANDBOX_WS_URL",
        "SANDBOX_AUTHORIZE_URL",
        "SANDBOX_SCRIPT_MASTER_BASE_URL",
        "Environment",
    ):
        assert name in tradesmart.__all__
    assert json.dumps(tradesmart.SANDBOX_BASE_URL)  # a plain str
