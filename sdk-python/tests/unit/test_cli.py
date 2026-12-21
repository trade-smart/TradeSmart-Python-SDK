"""``python -m tradesmart`` (login, token-path, logout)."""

from __future__ import annotations

import contextlib
import errno
import http.client
import json
import os
import runpy
import socket
import stat
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from collections.abc import Callable, Iterator
from email.message import Message
from pathlib import Path
from typing import Any

import pytest
import respx

from tests.conftest import BASE, fixture
from tradesmart import _cli, _environments
from tradesmart.auth import compute_checksum
from tradesmart.config import SANDBOX_AUTHORIZE_URL, SANDBOX_BASE_URL
from tradesmart.errors import TradeSmartError

SECRET = "test-secret-key"
APP_KEY = "test-app-key"


@pytest.fixture
def creds_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("TRADESMART_CLIENT_ID", "TEST123")
    monkeypatch.setenv("TRADESMART_APP_KEY", APP_KEY)
    monkeypatch.setenv("TRADESMART_SECRET_KEY", SECRET)


@pytest.fixture
def no_creds_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in ("TRADESMART_CLIENT_ID", "TRADESMART_APP_KEY", "TRADESMART_SECRET_KEY"):
        monkeypatch.delenv(name, raising=False)


@pytest.fixture
def answers(monkeypatch: pytest.MonkeyPatch) -> Iterator[list[str]]:
    """Queue of answers for ``input()``; the test fails if a prompt is unexpected."""
    queue: list[str] = []

    def fake_input(prompt: str = "") -> str:
        assert queue, f"unexpected prompt: {prompt!r}"
        return queue.pop(0)

    monkeypatch.setattr("builtins.input", fake_input)
    yield queue
    assert not queue, f"unused answers: {queue}"


@pytest.fixture
def no_browser(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    opened: list[str] = []
    monkeypatch.setattr(_cli.webbrowser, "open", lambda url: opened.append(url) or True)
    return opened


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _gen_acs_tok(router: respx.MockRouter, name: str = "gen_acs_tok_success") -> respx.Route:
    return router.post(f"{BASE}/GenAcsTok").respond(200, json=fixture(name))


def _assert_no_secrets(text: str) -> None:
    for secret in ("test-access-token", SECRET, "test-code", "test-refresh-token"):
        assert secret not in text


def test_browser_callback_path(
    creds_env: None,
    _no_saved_login: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    port = _free_port()
    replies: list[int] = []

    def redirect() -> None:  # what the browser does after the user logs in
        url = f"http://127.0.0.1:{port}/callback?code=test-code"
        with urllib.request.urlopen(url, timeout=5) as resp:  # noqa: S310 - fixed local URL
            replies.append(resp.status)

    def fake_open(url: str) -> bool:
        assert url.endswith(f"?client_id={APP_KEY}")
        thread = threading.Thread(target=redirect)
        thread.start()
        return True

    monkeypatch.setattr(_cli.webbrowser, "open", fake_open)
    with respx.mock(assert_all_mocked=True) as router:
        route = _gen_acs_tok(router)
        assert _cli.main(["login", "--port", str(port)]) == 0
    assert route.call_count == 1
    assert '"code":"test-code"' in route.calls.last.request.content.decode()
    assert _settled(replies, 1) == [200]
    saved = json.loads(_no_saved_login.read_text(encoding="utf-8"))
    assert saved["client_id"] == "TEST123"
    assert saved["access_token"] == "test-access-token"
    out = capsys.readouterr()
    assert "Test User" in out.out and "TEST123" in out.out
    assert "06:00 IST" in out.out
    assert str(_no_saved_login) in out.out
    assert "from_env() uses it" in out.out  # the default location: nothing else to set
    assert "Remove the saved login with `python -m tradesmart logout`." in out.out
    _assert_no_secrets(out.out + out.err)


def test_callback_ignores_other_paths_until_the_code_arrives(
    creds_env: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    port = _free_port()
    statuses: list[int] = []

    def requests() -> None:
        for path in ("/favicon.ico", "/callback", "/callback?code=test-code"):
            try:
                with urllib.request.urlopen(  # noqa: S310 - fixed local URL
                    f"http://127.0.0.1:{port}{path}", timeout=5
                ) as resp:
                    statuses.append(resp.status)
            except urllib.error.HTTPError as exc:
                statuses.append(exc.code)

    monkeypatch.setattr(
        _cli.webbrowser, "open", lambda url: threading.Thread(target=requests).start() or True
    )
    with respx.mock(assert_all_mocked=True) as router:
        _gen_acs_tok(router)
        assert _cli.main(["--port", str(port)]) == 0  # login is the default command
    assert _settled(statuses, 3) == [404, 400, 200]


def test_paste_code_path(
    creds_env: None,
    no_browser: list[str],
    answers: list[str],
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The hint below is the Linux/macOS form; Windows prints PowerShell/cmd (tested separately).
    monkeypatch.setattr(_cli._token_store, "_os_name", lambda: "posix")
    answers.append("  test-code  ")
    target = tmp_path / "custom" / "token.json"
    with respx.mock(assert_all_mocked=True) as router:
        route = _gen_acs_tok(router)
        assert _cli.main(["login", "--no-browser", "--token-file", str(target)]) == 0
    assert not no_browser  # --no-browser: the URL is printed instead
    assert '"code":"test-code"' in route.calls.last.request.content.decode()
    assert json.loads(target.read_text(encoding="utf-8"))["client_id"] == "TEST123"
    out = capsys.readouterr()
    assert f"?client_id={APP_KEY}" in out.out  # the login URL to open by hand
    assert str(target) in out.out
    # not the file from_env() reads by default: say how to point it there
    assert f"export TRADESMART_TOKEN_FILE='{target}'" in out.out
    assert "from_env() uses it" not in out.out
    # ... and how to remove exactly this file
    logout = f"`python -m tradesmart logout --token-file '{target}'`."
    assert f"Remove the saved login with {logout}" in out.out


def _login_to(target: Path, answers: list[str], capsys: pytest.CaptureFixture[str]) -> list[str]:
    answers.append("test-code")
    with respx.mock(assert_all_mocked=True) as router:
        _gen_acs_tok(router)
        assert _cli.main(["login", "--no-browser", "--token-file", str(target)]) == 0
    return capsys.readouterr().out.splitlines()


AWKWARD_DIR = "it's 100% $HOME my logins"


@pytest.mark.skipif(os.name != "posix", reason="runs the printed commands in sh")
def test_posix_hints_survive_the_shell(
    creds_env: None,
    no_browser: list[str],
    answers: list[str],
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(_cli._token_store, "_os_name", lambda: "posix")
    target = tmp_path / AWKWARD_DIR / "token.json"
    lines = _login_to(target, answers, capsys)
    (export,) = [ln.strip() for ln in lines if "export TRADESMART_TOKEN_FILE=" in ln]
    assert _sh(f'{export} && printf %s "$TRADESMART_TOKEN_FILE"') == str(target)
    (logout,) = [ln for ln in lines if ln.startswith("Remove the saved login with `")]
    quoted = logout.split("`")[1].split(" --token-file ", 1)[1]
    assert _sh(f'set -- {quoted}; printf %s "$1"') == str(target)
    assert not any("$env:" in ln or 'set "' in ln for ln in lines)  # POSIX: export only


def _sh(script: str) -> str:
    """Stdout of ``script`` run by /bin/sh (what a user pasting the hint would get)."""
    result = subprocess.run(  # noqa: S603 - the script is built by the test itself
        ["/bin/sh", "-c", script], capture_output=True, text=True, check=True
    )
    return result.stdout


def test_windows_hints_for_powershell_and_cmd(
    creds_env: None,
    no_browser: list[str],
    answers: list[str],
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(_cli._token_store, "_os_name", lambda: "nt")
    target = tmp_path / "my logins" / "token.json"
    out = "\n".join(_login_to(target, answers, capsys))
    assert f"PowerShell: $env:TRADESMART_TOKEN_FILE = '{target}'" in out
    assert f'cmd:        set "TRADESMART_TOKEN_FILE={target}"' in out
    assert "export " not in out
    # double quotes work in both PowerShell and cmd for a plain path
    assert f'`python -m tradesmart logout --token-file "{target}"`' in out


def test_windows_hints_for_an_awkward_path(
    creds_env: None,
    no_browser: list[str],
    answers: list[str],
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(_cli._token_store, "_os_name", lambda: "nt")
    target = tmp_path / AWKWARD_DIR / "token.json"
    out = "\n".join(_login_to(target, answers, capsys))
    quoted = "'" + str(target).replace("'", "''") + "'"  # PowerShell: '' inside '...'
    assert f"PowerShell: $env:TRADESMART_TOKEN_FILE = {quoted}" in out
    assert 'set "TRADESMART_TOKEN_FILE=' not in out  # % cannot be quoted for cmd
    assert "cmd:        (this path cannot be quoted safely for cmd; use PowerShell)" in out
    assert f"`python -m tradesmart logout --token-file {quoted}` (PowerShell)" in out


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("/home/me/token.json", "'/home/me/token.json'"),
        ("/a b/$x/100%", "'/a b/$x/100%'"),
        ("/it's", "'/it'\\''s'"),
    ],
)
def test_posix_quote(text: str, expected: str) -> None:
    assert _cli._posix_quote(text) == expected


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("C:\\a b\\t.json", "'C:\\a b\\t.json'"),
        ("C:\\$x\\100%", "'C:\\$x\\100%'"),
        ("C:\\it's", "'C:\\it''s'"),
        (f"C:\\it{chr(0x2019)}s", f"'C:\\it{chr(0x2019) * 2}s'"),  # a typographic quote
    ],
)
def test_powershell_quote(text: str, expected: str) -> None:
    assert _cli._powershell_quote(text) == expected


def test_cli_messages_are_ascii_only() -> None:
    """Redirected stderr on a legacy Windows code page must never fail to encode a message."""
    source = Path(_cli.__file__).read_text(encoding="utf-8")
    assert source.isascii(), [ln for ln in source.splitlines() if not ln.isascii()]


def test_paste_url_path(
    creds_env: None, no_browser: list[str], answers: list[str], _no_saved_login: Path
) -> None:
    answers.append("http://127.0.0.1:8080/callback?state=x&code=test-code")
    with respx.mock(assert_all_mocked=True) as router:
        route = _gen_acs_tok(router)
        assert _cli.main(["login", "--no-browser"]) == 0
    assert '"code":"test-code"' in route.calls.last.request.content.decode()
    assert _no_saved_login.exists()


@pytest.mark.parametrize("pasted", ["", "http://127.0.0.1:8080/callback?state=x"])
def test_paste_without_code_fails(
    creds_env: None,
    no_browser: list[str],
    answers: list[str],
    pasted: str,
    capsys: pytest.CaptureFixture[str],
) -> None:
    answers.append(pasted)
    with respx.mock(assert_all_mocked=True, assert_all_called=False) as router:
        assert _cli.main(["login", "--no-browser"]) == 1
    assert not router.calls
    assert "code" in capsys.readouterr().err


def test_timeout_falls_back_to_paste(
    creds_env: None,
    no_browser: list[str],
    answers: list[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(_cli, "_CALLBACK_TIMEOUT", 0.2)
    answers.append("test-code")
    with respx.mock(assert_all_mocked=True) as router:
        _gen_acs_tok(router)
        assert _cli.main(["login", "--port", str(_free_port())]) == 0
    assert len(no_browser) == 1


def test_busy_port_falls_back_to_paste(
    creds_env: None,
    no_browser: list[str],
    answers: list[str],
    capsys: pytest.CaptureFixture[str],
) -> None:
    answers.append("test-code")
    with socket.socket() as busy:
        busy.bind(("127.0.0.1", 0))
        busy.listen(1)
        port = busy.getsockname()[1]
        with respx.mock(assert_all_mocked=True) as router:
            _gen_acs_tok(router)
            assert _cli.main(["login", "--port", str(port)]) == 0
    assert str(port) in capsys.readouterr().err


def test_prompts_for_missing_credentials_and_hides_keys(
    no_creds_env: None,
    no_browser: list[str],
    answers: list[str],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    hidden: list[str] = []

    def fake_getpass(prompt: str = "") -> str:
        hidden.append(prompt)
        return {1: APP_KEY, 2: SECRET}[len(hidden)]

    monkeypatch.setattr(_cli.getpass, "getpass", fake_getpass)
    answers.extend(["TEST123", "test-code"])  # client id, then the pasted code
    with respx.mock(assert_all_mocked=True) as router:
        _gen_acs_tok(router)
        assert _cli.main(["login", "--no-browser"]) == 0
    assert len(hidden) == 2 and "secret" in hidden[1].lower()
    out = capsys.readouterr()
    assert SECRET not in out.out + out.err


def test_flags_override_environment(
    creds_env: None,
    no_browser: list[str],
    answers: list[str],
    monkeypatch: pytest.MonkeyPatch,
    _no_saved_login: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    answers.append("test-code")
    other_account = {**fixture("gen_acs_tok_success"), "uid": "OTHER1", "actid": "OTHER1"}
    with respx.mock(assert_all_mocked=True) as router:
        router.post(f"{BASE}/GenAcsTok").respond(200, json=other_account)
        code = _cli.main(
            ["login", "--no-browser", "--client-id", "OTHER1", "--app-key", "other-app-key"]
        )
    assert code == 0
    assert "?client_id=other-app-key" in capsys.readouterr().out
    assert json.loads(_no_saved_login.read_text(encoding="utf-8"))["client_id"] == "OTHER1"


@pytest.mark.parametrize(
    ("overrides", "account"),
    [({}, "TEST123"), ({"uid": None, "actid": "TEST123"}, "TEST123")],
    ids=["uid", "actid-only"],
)
def test_token_for_another_account_is_not_saved(
    creds_env: None,
    no_browser: list[str],
    answers: list[str],
    _no_saved_login: Path,
    capsys: pytest.CaptureFixture[str],
    overrides: dict[str, str | None],
    account: str,
) -> None:
    """A redirect carrying someone else's code (or a typo) must not be saved as this login."""
    answers.append("test-code")
    body = {**fixture("gen_acs_tok_success"), **overrides}
    body = {key: value for key, value in body.items() if value is not None}
    with respx.mock(assert_all_mocked=True) as router:
        router.post(f"{BASE}/GenAcsTok").respond(200, json=body)
        assert _cli.main(["login", "--no-browser", "--client-id", "VICTIM9"]) == 1
    assert not _no_saved_login.exists()
    out = capsys.readouterr()
    assert f"This login belongs to account {account}, not VICTIM9 - nothing was saved." in out.err
    _assert_no_secrets(out.out + out.err)


def test_matching_account_is_saved_as_the_server_spells_it(
    creds_env: None, no_browser: list[str], answers: list[str], _no_saved_login: Path
) -> None:
    answers.append("test-code")
    with respx.mock(assert_all_mocked=True) as router:
        _gen_acs_tok(router)
        assert _cli.main(["login", "--no-browser", "--client-id", "test123"]) == 0
    assert json.loads(_no_saved_login.read_text(encoding="utf-8"))["client_id"] == "TEST123"


def test_token_without_account_ids_is_saved_with_the_typed_client_id(
    creds_env: None, no_browser: list[str], answers: list[str], _no_saved_login: Path
) -> None:
    """GenAcsTok bodies without ``uid``/``actid`` cannot be checked: the typed id is kept."""
    answers.append("test-code")
    body = {
        key: value
        for key, value in fixture("gen_acs_tok_success").items()
        if key not in ("uid", "actid")
    }
    with respx.mock(assert_all_mocked=True) as router:
        router.post(f"{BASE}/GenAcsTok").respond(200, json=body)
        assert _cli.main(["login", "--no-browser", "--client-id", "typed1"]) == 0
    assert json.loads(_no_saved_login.read_text(encoding="utf-8"))["client_id"] == "typed1"


def test_wait_polls_in_short_slices_so_ctrl_c_is_seen() -> None:
    class FakeServer:
        auth_code: str | None = None
        timeout: float | None = None

        def __init__(self) -> None:
            self.timeouts: list[float] = []

        def handle_request(self) -> None:
            assert self.timeout is not None
            self.timeouts.append(self.timeout)
            if len(self.timeouts) == 3:
                self.auth_code = "test-code"

    server = FakeServer()
    assert _cli._wait_for_code(server, 120.0) == "test-code"  # type: ignore[arg-type]
    assert server.timeouts and max(server.timeouts) <= 0.5


def test_callback_server_errors_are_silent(capsys: pytest.CaptureFixture[str]) -> None:
    server = _cli._CallbackServer(("127.0.0.1", 0), _cli._CallbackHandler)
    try:
        try:
            raise ConnectionResetError("browser went away")
        except ConnectionResetError:
            server.handle_error(None, ("127.0.0.1", 1))  # type: ignore[arg-type]
    finally:
        server.server_close()
    out = capsys.readouterr()
    assert out.err == "" and out.out == ""


def test_login_help_warns_about_flags_and_port(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit):
        _cli.main(["login", "--help"])
    text = " ".join(capsys.readouterr().out.split())
    assert "prefer TRADESMART_APP_KEY or the prompt" in text
    assert "visible to other local users" in text
    assert "must match the Redirect URL registered with TradeSmart" in text


def test_failure_exits_1_without_secrets(
    creds_env: None,
    no_browser: list[str],
    answers: list[str],
    _no_saved_login: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    answers.append("test-code")
    with respx.mock(assert_all_mocked=True) as router:
        route = router.post(f"{BASE}/GenAcsTok").respond(200, json=fixture("errors")["no_data"])
        assert _cli.main(["login", "--no-browser"]) == 1
    assert route.call_count == 1  # never retried: the code is single-use
    out = capsys.readouterr()
    assert "Login failed" in out.err
    assert fixture("errors")["no_data"]["emsg"] in out.err
    _assert_no_secrets(out.out + out.err)
    assert not _no_saved_login.exists()


def test_unwritable_token_file_exits_1_without_the_token(
    creds_env: None,
    no_browser: list[str],
    answers: list[str],
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    answers.append("test-code")
    target = tmp_path / "token.json"
    target.mkdir()
    with respx.mock(assert_all_mocked=True) as router:
        _gen_acs_tok(router)
        assert _cli.main(["login", "--no-browser", "--token-file", str(target)]) == 1
    out = capsys.readouterr()
    assert str(target) in out.err
    _assert_no_secrets(out.out + out.err)


@pytest.mark.parametrize("missing", ["client id", "app key", "secret key"])
def test_empty_credentials_are_usage_errors(
    no_creds_env: None,
    no_browser: list[str],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    missing: str,
) -> None:
    values = {"client id": "TEST123", "app key": APP_KEY, "secret key": SECRET}
    values[missing] = " "
    monkeypatch.setattr("builtins.input", lambda prompt="": values["client id"])
    hidden = iter([values["app key"], values["secret key"]])
    monkeypatch.setattr(_cli.getpass, "getpass", lambda prompt="": next(hidden))
    with respx.mock(assert_all_mocked=True, assert_all_called=False) as router:
        assert _cli.main(["login", "--no-browser"]) == 2
    assert not router.calls
    assert missing in capsys.readouterr().err.lower()


def test_no_terminal_input_is_a_usage_error(
    no_creds_env: None, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    def eof(prompt: str = "") -> str:
        raise EOFError

    monkeypatch.setattr("builtins.input", eof)
    assert _cli.main(["login", "--no-browser"]) == 2
    assert "TRADESMART_CLIENT_ID" in capsys.readouterr().err


@pytest.mark.parametrize("port", ["0", "70000", "x"])
def test_bad_port_is_a_usage_error(port: str) -> None:
    with pytest.raises(SystemExit) as info:
        _cli.main(["login", "--port", port])
    assert info.value.code == 2


def test_token_path_prints_the_path(
    _no_saved_login: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert _cli.main(["token-path"]) == 0
    assert capsys.readouterr().out.strip() == str(_no_saved_login)


def test_token_path_honours_token_file_flag(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert _cli.main(["token-path", "--token-file", str(tmp_path / "x.json")]) == 0
    assert capsys.readouterr().out.strip() == str(tmp_path / "x.json")


def test_logout_removes_the_file(_no_saved_login: Path, capsys: pytest.CaptureFixture[str]) -> None:
    _no_saved_login.write_text("{}", encoding="utf-8")
    assert _cli.main(["logout"]) == 0
    assert not _no_saved_login.exists()
    assert str(_no_saved_login) in capsys.readouterr().out


def test_logout_without_saved_login(
    _no_saved_login: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert _cli.main(["logout"]) == 0
    assert "no saved login" in capsys.readouterr().out.lower()


def test_logout_failure_exits_1(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    target = tmp_path / "token.json"
    target.mkdir()
    (target / "keep").write_text("x", encoding="utf-8")
    assert _cli.main(["logout", "--token-file", str(target)]) == 1
    assert str(target) in capsys.readouterr().err


@pytest.mark.skipif(os.name != "posix", reason="POSIX permission bits")
def test_cli_token_file_is_owner_only(
    creds_env: None, no_browser: list[str], answers: list[str], _no_saved_login: Path
) -> None:
    answers.append("test-code")
    with respx.mock(assert_all_mocked=True) as router:
        _gen_acs_tok(router)
        assert _cli.main(["login", "--no-browser"]) == 0
    assert stat.S_IMODE(_no_saved_login.stat().st_mode) == 0o600


@pytest.mark.parametrize("args", [["--help"], ["login", "--help"], ["logout", "--help"]])
def test_help_exits_0(args: list[str], capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit) as info:
        _cli.main(args)
    assert info.value.code == 0
    assert "usage" in capsys.readouterr().out.lower()


def test_main_module_runs_the_cli(
    monkeypatch: pytest.MonkeyPatch, _no_saved_login: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(sys, "argv", ["tradesmart", "token-path"])
    with pytest.raises(SystemExit) as info:
        runpy.run_module("tradesmart", run_name="__main__")
    assert info.value.code == 0
    assert capsys.readouterr().out.strip() == str(_no_saved_login)


def test_ctrl_c_is_reported_without_a_traceback(
    creds_env: None,
    no_browser: list[str],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    def interrupt(prompt: str = "") -> str:
        raise KeyboardInterrupt

    monkeypatch.setattr("builtins.input", interrupt)
    assert _cli.main(["login", "--no-browser"]) == 1
    assert "Cancelled" in capsys.readouterr().err


def test_python_dash_m_help_exits_0() -> None:
    result = subprocess.run(  # noqa: S603 - fixed arguments
        [sys.executable, "-m", "tradesmart", "--help"],
        capture_output=True,
        text=True,
        timeout=300,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    assert "login" in result.stdout and "logout" in result.stdout


# --- --listen-host: automatic login from inside a container ---------------------------------

_ALL_INTERFACES = "0.0.0.0"  # noqa: S104 - the container-side bind under test


def _settled(results: list[int], count: int, timeout: float = 5.0) -> list[int]:
    """``results`` once a helper thread has added ``count`` items (or after ``timeout``).

    The login returns as soon as the callback server has the code, which can be before the
    thread that sent the request has stored the reply: checking at once is a race.
    """
    deadline = time.monotonic() + timeout
    while len(results) < count and time.monotonic() < deadline:
        time.sleep(0.01)
    return results


def _redirect_after_open(port: int, replies: list[int]) -> Callable[[str], bool]:
    """A ``webbrowser.open`` stand-in that delivers the redirect over 127.0.0.1."""

    def fake_open(url: str) -> bool:
        def redirect() -> None:
            target = f"http://127.0.0.1:{port}/callback?code=test-code"
            with urllib.request.urlopen(target, timeout=5) as resp:  # noqa: S310 - local URL
                replies.append(resp.status)

        threading.Thread(target=redirect).start()
        return True

    return fake_open


@pytest.mark.parametrize("host", ["127.0.0.1", _ALL_INTERFACES])
def test_listen_host_binds_the_given_address(
    host: str,
    creds_env: None,
    _no_saved_login: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    port = _free_port()
    replies: list[int] = []
    bound: list[str] = []
    real_init = _cli._CallbackServer.__init__

    def spy(self: _cli._CallbackServer, address: tuple[str, int], handler: Any) -> None:
        bound.append(address[0])
        real_init(self, address, handler)

    monkeypatch.setattr(_cli._CallbackServer, "__init__", spy)
    monkeypatch.setattr(_cli.webbrowser, "open", _redirect_after_open(port, replies))
    with respx.mock(assert_all_mocked=True) as router:
        _gen_acs_tok(router)
        assert _cli.main(["login", "--port", str(port), "--listen-host", host]) == 0
    assert bound == [host]
    assert _settled(replies, 1) == [200]
    out = capsys.readouterr()
    assert f"http://127.0.0.1:{port}/callback" in out.out  # the redirect URL is always loopback
    assert _ALL_INTERFACES not in out.out
    if host == _ALL_INTERFACES:  # one warning, on stderr, only for a non-loopback address
        assert out.err.count("Warning") == 1
        assert "login code" in out.err
        assert "published to 127.0.0.1" in out.err
    else:
        assert "Warning" not in out.err


def test_default_listen_host_is_loopback_and_silent(
    creds_env: None,
    _no_saved_login: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    port = _free_port()
    bound: list[str] = []
    real_init = _cli._CallbackServer.__init__

    def spy(self: _cli._CallbackServer, address: tuple[str, int], handler: Any) -> None:
        bound.append(address[0])
        real_init(self, address, handler)

    monkeypatch.setattr(_cli._CallbackServer, "__init__", spy)
    monkeypatch.setattr(_cli.webbrowser, "open", _redirect_after_open(port, []))
    with respx.mock(assert_all_mocked=True) as router:
        _gen_acs_tok(router)
        assert _cli.main(["login", "--port", str(port)]) == 0
    assert bound == ["127.0.0.1"]
    assert "Warning" not in capsys.readouterr().err


@pytest.mark.parametrize("host", ["localhost", "example.com", "", "300.1.1.1", "0.0.0.0/0"])
def test_invalid_listen_host_is_a_usage_error(
    host: str, capsys: pytest.CaptureFixture[str]
) -> None:
    with pytest.raises(SystemExit) as info:
        _cli.main(["login", "--listen-host", host])
    assert info.value.code == 2
    assert "not an IP address" in capsys.readouterr().err


def test_listen_host_is_documented_in_login_help(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit):
        _cli.main(["login", "--help"])
    text = " ".join(capsys.readouterr().out.split())
    assert "--listen-host HOST" in text
    assert "container" in text
    assert "127.0.0.1:8080:8080" in text


def test_no_browser_still_does_not_listen(
    creds_env: None,
    _no_saved_login: Path,
    answers: list[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def boom(*args: object, **kwargs: object) -> None:
        raise AssertionError("must not listen with --no-browser")

    monkeypatch.setattr(_cli, "_CallbackServer", boom)
    answers.append("test-code")
    with respx.mock(assert_all_mocked=True) as router:
        _gen_acs_tok(router)
        assert _cli.main(["login", "--no-browser", "--listen-host", _ALL_INTERFACES]) == 0


def test_without_a_browser_the_url_is_shown_and_the_redirect_is_awaited(
    creds_env: None,
    _no_saved_login: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    port = _free_port()
    replies: list[int] = []
    deliver = _redirect_after_open(port, replies)
    monkeypatch.setattr(_cli.webbrowser, "open", lambda url: deliver(url) and False)
    with respx.mock(assert_all_mocked=True) as router:
        _gen_acs_tok(router)
        assert _cli.main(["login", "--port", str(port)]) == 0
    text = " ".join(capsys.readouterr().out.split())
    assert (
        "Open this URL in your browser and log in; this window continues by itself "
        "after the redirect." in text
    )
    assert _settled(replies, 1) == [200]


_COMPOSE = Path(__file__).resolve().parents[2] / "compose.yaml"


def _compose_service(name: str) -> list[str]:
    """Lines of a ``services:`` entry (text check; no YAML dependency)."""
    lines = _COMPOSE.read_text(encoding="utf-8").splitlines()
    start = lines.index(f"  {name}:")
    block: list[str] = []
    for line in lines[start + 1 :]:
        if line.strip() and not line.startswith("    "):
            break
        block.append(line)
    return block


_SWITCH_VARIABLES = (
    "TRADESMART_ENVIRONMENT",
    "TRADESMART_SANDBOX_CLIENT_ID",
    "TRADESMART_SANDBOX_APP_KEY",
    "TRADESMART_SANDBOX_SECRET_KEY",
    "TRADESMART_SANDBOX_ACCESS_TOKEN",
)


def _shared_variables() -> list[str]:
    """The names the shared ``x-sdk`` block passes to every service using it."""
    shared = _COMPOSE.read_text(encoding="utf-8").split("\nservices:\n", 1)[0]
    block = shared.split("  environment:\n", 1)[1]
    return [ln.strip()[2:] for ln in block.splitlines() if ln.strip().startswith("- ")]


def test_compose_login_service_passes_the_environment_switch() -> None:
    # The login service (only) sees TRADESMART_ENVIRONMENT and the sandbox values, keys without
    # values. Its own environment list replaces the shared block's (a YAML merge is shallow), so
    # it repeats every shared name. TRADESMART_SANDBOX_TOKEN_FILE is left out: a host path means
    # nothing inside the container, whose volume already holds both default token files.
    login = [ln.strip() for ln in _compose_service("login")]
    shared = _shared_variables()
    assert "TRADESMART_TOKEN_FILE" in shared and "TRADESMART_CLIENT_ID" in shared
    for name in (*shared, *_SWITCH_VARIABLES):
        assert f"- {name}" in login
    assert "- TRADESMART_SANDBOX_TOKEN_FILE" not in login
    text = _COMPOSE.read_text(encoding="utf-8")
    shared_text = text.split("\nservices:\n", 1)[0]
    for name in (*_SWITCH_VARIABLES, "TRADESMART_SANDBOX_TOKEN_FILE"):
        assert name not in shared_text
        for service in ("dev", "py311", "py313", "py314", "py315"):
            assert name not in "\n".join(_compose_service(service))


def test_compose_login_service_publishes_only_host_loopback() -> None:
    block = _compose_service("login")
    ports = [ln.strip() for ln in block if ln.strip().startswith("- ") and ":8080" in ln]
    assert ports == ['- "127.0.0.1:8080:8080"']
    assert not any("0.0.0.0:" in ln for ln in block)


def test_relative_token_file_is_resolved_to_an_absolute_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.chdir(tmp_path)
    assert _cli.main(["token-path", "--token-file", "rel.json"]) == 0
    printed = capsys.readouterr().out.strip()
    assert Path(printed).is_absolute()
    assert Path(printed) == tmp_path / "rel.json"


def test_relative_token_file_variable_is_printed_as_an_absolute_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("TRADESMART_TOKEN_FILE", os.path.join("rel", "token.json"))
    assert _cli.main(["token-path"]) == 0
    assert Path(capsys.readouterr().out.strip()) == tmp_path / "rel" / "token.json"


@pytest.mark.skipif(os.name != "posix", reason="symlinks")
def test_symlinked_token_file_keeps_its_link_path(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    real = tmp_path / "real.json"
    real.write_text("{}", encoding="utf-8")
    link = tmp_path / "link.json"
    link.symlink_to(real)
    assert _cli.main(["token-path", "--token-file", str(link)]) == 0
    assert capsys.readouterr().out.strip() == str(link)


def test_login_with_relative_token_file_prints_absolute_hints(
    creds_env: None,
    no_browser: list[str],
    answers: list[str],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.chdir(tmp_path)
    answers.append("test-code")
    with respx.mock(assert_all_mocked=True) as router:
        _gen_acs_tok(router)
        assert _cli.main(["login", "--no-browser", "--token-file", "tok.json"]) == 0
    out = capsys.readouterr().out
    assert str(tmp_path / "tok.json") in out
    assert "'tok.json'" not in out and '"tok.json"' not in out


def test_idle_connection_does_not_delay_the_real_redirect(
    creds_env: None, _no_saved_login: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    port = _free_port()
    idle: list[socket.socket] = []
    replies: list[int] = []

    def fake_open(url: str) -> bool:
        idle.append(socket.create_connection(("127.0.0.1", port), timeout=5))  # sends nothing

        def redirect() -> None:
            with urllib.request.urlopen(  # noqa: S310 - fixed local URL
                f"http://127.0.0.1:{port}/callback?code=test-code", timeout=5
            ) as resp:
                replies.append(resp.status)

        threading.Thread(target=redirect).start()
        return True

    monkeypatch.setattr(_cli.webbrowser, "open", fake_open)
    started = time.monotonic()
    try:
        with respx.mock(assert_all_mocked=True) as router:
            _gen_acs_tok(router)
            assert _cli.main(["login", "--port", str(port)]) == 0
    finally:
        for sock in idle:
            sock.close()
    assert time.monotonic() - started < 8
    assert _settled(replies, 1) == [200]


def test_code_is_published_only_after_the_reply_is_written(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    port = _free_port()
    server = _cli._CallbackServer(("127.0.0.1", port), _cli._CallbackHandler)
    real_reply = _cli._CallbackHandler._reply
    reply_done = threading.Event()

    def slow_reply(self: _cli._CallbackHandler, status: int, text: str) -> None:
        time.sleep(0.8)
        real_reply(self, status, text)
        reply_done.set()

    monkeypatch.setattr(_cli._CallbackHandler, "_reply", slow_reply)
    result: dict[str, Any] = {}

    def browser() -> None:
        url = f"http://127.0.0.1:{port}/callback?code=test-code"
        with urllib.request.urlopen(url, timeout=5) as resp:  # noqa: S310
            result["status"] = resp.status
            result["body"] = resp.read().decode()

    thread = threading.Thread(target=browser)
    thread.start()
    try:
        assert _cli._wait_for_code(server, 10.0) == "test-code"
        assert reply_done.is_set()  # the reply was written before the code became visible
        thread.join(5)
        assert result["status"] == 200 and "Login complete" in result["body"]
    finally:
        thread.join(5)
        server.server_close()


def test_code_is_published_even_when_the_reply_cannot_be_written(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    port = _free_port()
    server = _cli._CallbackServer(("127.0.0.1", port), _cli._CallbackHandler)

    def broken_reply(self: _cli._CallbackHandler, status: int, text: str) -> None:
        raise BrokenPipeError("browser closed early")

    monkeypatch.setattr(_cli._CallbackHandler, "_reply", broken_reply)

    def browser() -> None:
        with contextlib.suppress(OSError):  # the server never answers
            urllib.request.urlopen(  # noqa: S310
                f"http://127.0.0.1:{port}/callback?code=test-code", timeout=5
            ).close()

    thread = threading.Thread(target=browser)
    thread.start()
    try:
        assert _cli._wait_for_code(server, 10.0) == "test-code"
    finally:
        thread.join(5)
        server.server_close()


def test_second_callback_gets_login_already_received() -> None:
    port = _free_port()
    server = _cli._CallbackServer(("127.0.0.1", port), _cli._CallbackHandler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()

    def get(code: str) -> tuple[int, str]:
        url = f"http://127.0.0.1:{port}/callback?code={code}"
        try:
            with urllib.request.urlopen(url, timeout=5) as resp:  # noqa: S310
                return int(resp.status), str(resp.read().decode())
        except urllib.error.HTTPError as exc:
            return exc.code, exc.read().decode()

    try:
        assert get("first")[0] == 200
        status, body = get("second")
        assert status != 200 and "already received" in body
        deadline = time.monotonic() + 5
        while server.auth_code is None and time.monotonic() < deadline:
            time.sleep(0.01)
        assert server.auth_code == "first"
    finally:
        server.shutdown()
        server.server_close()


@pytest.mark.parametrize("host", ["::1", "::", "fe80::1"])
def test_ipv6_listen_host_is_a_usage_error(host: str, capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit) as info:
        _cli.main(["login", "--listen-host", host])
    assert info.value.code == 2
    assert "IPv4" in capsys.readouterr().err


def test_compose_login_service_builds_like_dev() -> None:
    login = [ln.strip() for ln in _compose_service("login")]
    assert "build:" in login
    assert "context: ." in login
    assert 'PYTHON_VERSION: "3.12"' in login


def test_pytest_addopts_exclude_the_order_suite_by_default() -> None:
    text = (Path(__file__).resolve().parents[2] / "pyproject.toml").read_text(encoding="utf-8")
    assert "not live_orders" in text


def test_every_live_order_test_module_carries_the_marker() -> None:
    folder = Path(__file__).resolve().parents[1] / "live_orders"
    for module in folder.glob("test_*.py"):
        assert "pytestmark = pytest.mark.live_orders" in module.read_text(encoding="utf-8")


def test_no_license_classifier_next_to_the_license_expression() -> None:
    text = (Path(__file__).resolve().parents[2] / "pyproject.toml").read_text(encoding="utf-8")
    assert 'license = "Apache-2.0"' in text
    assert 'license-files = ["LICENSE", "NOTICE"]' in text
    assert "License ::" not in text


def test_licence_files_are_apache_2_0_owned_by_the_company() -> None:
    root = Path(__file__).resolve().parents[2]
    licence = (root / "LICENSE").read_text(encoding="utf-8")
    notice = (root / "NOTICE").read_text(encoding="utf-8")
    assert "Apache License" in licence
    assert "Version 2.0, January 2004" in licence
    assert "MIT License" not in licence
    assert "Copyright 2026 TradeSmart Fintech Securities Limited" in notice


def test_compose_login_service_entrypoint_listens_on_all_container_interfaces() -> None:
    text = "\n".join(_compose_service("login"))
    assert 'entrypoint: ["python", "-m", "tradesmart", "login", "--listen-host", "0.0.0.0"]' in text
    assert "tradesmart-login:/root/.config/tradesmart" in "\n".join(
        _COMPOSE.read_text(encoding="utf-8").splitlines()
    )


# --- Callback request checks (Host, Sec-Fetch) and the CLI's lines of server text ---------------


@contextlib.contextmanager
def _serving() -> Iterator[tuple[_cli._CallbackServer, int]]:
    port = _free_port()
    server = _cli._CallbackServer(("127.0.0.1", port), _cli._CallbackHandler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield server, port
    finally:
        server.shutdown()
        server.server_close()
        thread.join(5)


def _raw_get(port: int, path: str, headers: dict[str, str], *, host: str | None) -> tuple[int, str]:
    """A GET with exactly these headers: ``host=None`` sends no Host header at all."""
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
    try:
        conn.putrequest("GET", path, skip_host=True, skip_accept_encoding=True)
        if host is not None:
            conn.putheader("Host", host)
        for name, value in headers.items():
            conn.putheader(name, value)
        conn.endheaders()
        resp = conn.getresponse()
        return resp.status, resp.read().decode()
    finally:
        conn.close()


def _wait_code(server: _cli._CallbackServer, timeout: float = 5.0) -> str | None:
    deadline = time.monotonic() + timeout
    while server.auth_code is None and time.monotonic() < deadline:
        time.sleep(0.01)
    return server.auth_code


@pytest.mark.parametrize(
    "host", ["127.0.0.1:{p}", "localhost:{p}", "LOCALHOST:{p}", "[::1]:{p}", "localhost"]
)
def test_host_header_allowed(host: str) -> None:
    with _serving() as (server, port):
        status, _ = _raw_get(port, "/callback?code=c1", {}, host=host.format(p=port))
        assert status == 200
        assert _wait_code(server) == "c1"


def test_host_header_refused_once(capsys: pytest.CaptureFixture[str]) -> None:
    with _serving() as (server, port):
        for host in (f"127.0.0.1.evil.test:{port}", "example.com", "evil.test:80", None):
            status, body = _raw_get(port, "/callback?code=stolen", {}, host=host)
            assert (status, body) == (400, "Bad request.")
        assert server.auth_code is None
        status, _ = _raw_get(port, "/callback?code=real", {}, host=f"127.0.0.1:{port}")
        assert status == 200  # the refused requests did not use up the single code
        assert _wait_code(server) == "real"
    err = capsys.readouterr().err
    assert "Host" in err
    assert len([line for line in err.splitlines() if line.strip()]) == 1  # once per kind
    assert "evil" not in err and "example.com" not in err and "stolen" not in err


def test_listen_host_is_allowed_as_a_host_header() -> None:
    port = _free_port()
    server = _cli._CallbackServer((_ALL_INTERFACES, port), _cli._CallbackHandler)
    assert server.listen_host == _ALL_INTERFACES
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        status, _ = _raw_get(port, "/callback?code=c2", {}, host=f"{_ALL_INTERFACES}:{port}")
        assert status == 200
        assert _wait_code(server) == "c2"
    finally:
        server.shutdown()
        server.server_close()


@pytest.mark.parametrize(
    "headers",
    [
        {"Sec-Fetch-Mode": "cors"},
        {"Sec-Fetch-Dest": "image"},
        {"Sec-Fetch-Mode": "navigate", "Sec-Fetch-Dest": "image"},
        {"Sec-Fetch-Mode": "no-cors", "Sec-Fetch-Dest": "document"},
    ],
)
def test_sec_fetch_not_navigation_refused(
    headers: dict[str, str], capsys: pytest.CaptureFixture[str]
) -> None:
    with _serving() as (server, port):
        host = f"127.0.0.1:{port}"
        for _ in range(2):
            status, body = _raw_get(port, "/callback?code=stolen", headers, host=host)
            assert (status, body) == (400, "Bad request.")
        assert server.auth_code is None
        status, _ = _raw_get(port, "/callback?code=real", {}, host=host)
        assert status == 200
        assert _wait_code(server) == "real"
    err = capsys.readouterr().err
    assert len([line for line in err.splitlines() if line.strip()]) == 1
    assert "stolen" not in err


@pytest.mark.parametrize(
    "headers",
    [{"Sec-Fetch-Mode": "navigate", "Sec-Fetch-Dest": "document"}, {}],
    ids=["navigation", "absent"],
)
def test_sec_fetch_navigation_or_absent_accepted(headers: dict[str, str]) -> None:
    with _serving() as (server, port):
        status, _ = _raw_get(port, "/callback?code=c3", headers, host=f"localhost:{port}")
        assert status == 200
        assert _wait_code(server) == "c3"


def test_host_and_sec_fetch_checks_as_functions() -> None:
    assert _cli._host_allowed("LocalHost:8080", "127.0.0.1")
    assert _cli._host_allowed("[::1]", "127.0.0.1")
    assert not _cli._host_allowed(None, "127.0.0.1")
    assert not _cli._host_allowed("localhost:notaport", "127.0.0.1")
    assert not _cli._host_allowed("localhost.evil.test", "127.0.0.1")
    assert not _cli._not_a_navigation(Message())
    msg = Message()
    msg["Sec-Fetch-Mode"] = " Navigate "
    assert not _cli._not_a_navigation(msg)


def _failing_server(error: OSError) -> Callable[..., Any]:
    def build(*args: Any, **kwargs: Any) -> Any:
        raise error

    return build


def _address_in_use_variants() -> list[OSError]:
    plain = OSError(errno.EADDRINUSE, "Address already in use")
    windows = OSError(10048, "Only one usage of each socket address is normally permitted")
    windows.winerror = 10048  # type: ignore[attr-defined]  # only Windows sets it itself
    return [plain, windows]


@pytest.mark.parametrize("error", _address_in_use_variants(), ids=["errno", "winerror"])
def test_busy_port_opens_no_browser(
    error: OSError,
    creds_env: None,
    no_browser: list[str],
    answers: list[str],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setattr(_cli, "_CallbackServer", _failing_server(error))
    answers.append("test-code")
    with respx.mock(assert_all_mocked=True) as router:
        _gen_acs_tok(router)
        assert _cli.main(["login", "--port", "8123"]) == 0
    assert no_browser == []  # the redirect would reach the program holding the port
    out = capsys.readouterr()
    assert "port 8123" in out.err and "another program is listening" in out.err
    assert "browser is not opened" in out.err
    assert "https://" in out.out  # the URL is printed to open by hand
    assert "Paste the `code`" in out.out


def test_busy_port_with_a_real_listener_opens_no_browser(
    creds_env: None, no_browser: list[str], answers: list[str]
) -> None:
    answers.append("test-code")
    with socket.socket() as busy:
        busy.bind(("127.0.0.1", 0))
        busy.listen(1)
        port = busy.getsockname()[1]
        with respx.mock(assert_all_mocked=True) as router:
            _gen_acs_tok(router)
            assert _cli.main(["login", "--port", str(port)]) == 0
    assert no_browser == []


def test_other_bind_error_still_opens_browser(
    creds_env: None,
    no_browser: list[str],
    answers: list[str],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    error = OSError(errno.EACCES, "Permission denied")
    monkeypatch.setattr(_cli, "_CallbackServer", _failing_server(error))
    answers.append("test-code")
    with respx.mock(assert_all_mocked=True) as router:
        _gen_acs_tok(router)
        assert _cli.main(["login", "--port", "8123"]) == 0
    assert len(no_browser) == 1
    assert "paste the code instead" in capsys.readouterr().err


def test_account_lines_cleaned(
    creds_env: None,
    no_browser: list[str],
    answers: list[str],
    _no_saved_login: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    answers.append("test-code")
    body = {**fixture("gen_acs_tok_success"), "uname": "Ann\u202eX"}
    with respx.mock(assert_all_mocked=True) as router:
        router.post(f"{BASE}/GenAcsTok").respond(200, json=body)
        assert _cli.main(["login", "--no-browser"]) == 0
    out = capsys.readouterr().out
    assert "Logged in as Ann X (TEST123)." in out
    assert "\u202e" not in out


def test_long_account_name_is_cut(
    creds_env: None,
    no_browser: list[str],
    answers: list[str],
    _no_saved_login: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    answers.append("test-code")
    body = {**fixture("gen_acs_tok_success"), "uname": "n" * 600}
    with respx.mock(assert_all_mocked=True) as router:
        router.post(f"{BASE}/GenAcsTok").respond(200, json=body)
        assert _cli.main(["login", "--no-browser"]) == 0
    lines = capsys.readouterr().out.splitlines()
    line = next(ln for ln in lines if ln.startswith("Logged in as "))
    assert line == f"Logged in as {'n' * 500}… (TEST123)."


def test_mismatched_account_line_is_cleaned(
    creds_env: None,
    no_browser: list[str],
    answers: list[str],
    _no_saved_login: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    answers.append("test-code")
    body = {**fixture("gen_acs_tok_success"), "uid": "ab\x1bc"}
    with respx.mock(assert_all_mocked=True) as router:
        router.post(f"{BASE}/GenAcsTok").respond(200, json=body)
        assert _cli.main(["login", "--no-browser", "--client-id", "VICTIM9"]) == 1
    err = capsys.readouterr().err
    assert "This login belongs to account ab c, not VICTIM9 - nothing was saved." in err
    assert "\x1b" not in err


def test_login_failed_line_is_cleaned(
    creds_env: None,
    no_browser: list[str],
    answers: list[str],
    _no_saved_login: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    def refuse(self: Any, code: str) -> Any:
        raise TradeSmartError("bad\x1b[31m code\u202e!")

    monkeypatch.setattr(_cli.TradeSmart, "generate_session", refuse)
    answers.append("test-code")
    assert _cli.main(["login", "--no-browser"]) == 1
    err = capsys.readouterr().err
    assert "Login failed: bad [31m code !" in err
    assert "\x1b" not in err and "\u202e" not in err


# --- the sandbox (spec 6.6 and 6.8) -------------------------------------------------------------

SANDBOX_FIRST_LINE = "SANDBOX: logging in to the TradeSmart sandbox (UAT), not your live account."
SANDBOX_FIRST_LOGIN_HINT = (
    "No sandbox access yet? Email support@tradesmartonline.in or call 022 6120 8000."
)
SANDBOX_APP_KEY = "synthetic-sandbox-app-key"
SANDBOX_SECRET = "synthetic-sandbox-secret-key"
SANDBOX_LOGIN = "python -m tradesmart login --sandbox"


def _assert_no_sandbox_secrets(text: str) -> None:
    _assert_no_secrets(text)
    assert SANDBOX_SECRET not in text


@pytest.fixture
def sandbox_file(_no_saved_login: Path) -> Path:
    """The sandbox token file of the tests (``TRADESMART_SANDBOX_TOKEN_FILE``, conftest)."""
    return _no_saved_login.parent / "sandbox-token.json"


@pytest.fixture
def sandbox_creds_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("TRADESMART_SANDBOX_CLIENT_ID", "TEST123")
    monkeypatch.setenv("TRADESMART_SANDBOX_APP_KEY", SANDBOX_APP_KEY)
    monkeypatch.setenv("TRADESMART_SANDBOX_SECRET_KEY", SANDBOX_SECRET)


def _sandbox_gen_acs_tok(router: respx.MockRouter) -> respx.Route:
    return router.post(f"{SANDBOX_BASE_URL}/GenAcsTok").respond(
        200, json=fixture("gen_acs_tok_success")
    )


def _login_file(path: Path, environment: str | None) -> bytes:
    """Write a saved login of ``environment`` (``None``: the production form, no field)."""
    content: dict[str, str] = {
        "client_id": "TEST123",
        "access_token": "synthetic-saved-token",
        "issued_at": "2026-12-10T09:00:00+05:30",
        "expires_at": "2026-12-11T06:00:00+05:30",
    }
    if environment is not None:
        content["environment"] = environment
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(content), encoding="utf-8")
    return path.read_bytes()


@pytest.mark.parametrize("command", ["login", "token-path", "logout"])
def test_sandbox_flag_on_every_command(command: str, capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit) as info:
        _cli.main([command, "--sandbox", "--help"])
    assert info.value.code == 0
    assert "--sandbox" in capsys.readouterr().out


def test_token_path_sandbox_prints_the_sandbox_path(
    sandbox_file: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert _cli.main(["token-path", "--sandbox"]) == 0
    assert capsys.readouterr().out.strip() == str(sandbox_file)


def test_token_path_sandbox_default_sits_beside_the_production_default(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.delenv("TRADESMART_TOKEN_FILE")
    monkeypatch.delenv("TRADESMART_SANDBOX_TOKEN_FILE")
    monkeypatch.setattr(_cli._token_store, "_os_name", lambda: "posix")
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
    assert _cli.main(["token-path", "--sandbox"]) == 0
    assert _cli.main(["token-path"]) == 0
    sandbox, production = capsys.readouterr().out.split()
    assert sandbox == str(tmp_path / "tradesmart" / "sandbox-token.json")
    assert production == str(tmp_path / "tradesmart" / "token.json")


def test_sandbox_login_paste_path_prints_the_sandbox_texts(
    sandbox_creds_env: None,
    creds_env: None,
    no_browser: list[str],
    answers: list[str],
    sandbox_file: Path,
    _no_saved_login: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    answers.append("test-code")
    with respx.mock(assert_all_mocked=True) as router:
        route = _sandbox_gen_acs_tok(router)
        assert _cli.main(["login", "--sandbox", "--no-browser"]) == 0
    assert route.call_count == 1
    saved = json.loads(sandbox_file.read_text(encoding="utf-8"))
    assert saved["environment"] == "sandbox"
    assert saved["client_id"] == "TEST123"
    assert not _no_saved_login.exists()
    out = capsys.readouterr()
    lines = out.out.splitlines()
    assert lines[0] == SANDBOX_FIRST_LINE
    url = next(ln for ln in lines if ln.startswith("https://"))
    assert url.startswith(SANDBOX_AUTHORIZE_URL)
    assert url.endswith(f"?client_id={SANDBOX_APP_KEY}")
    assert "Logged in to the SANDBOX as Test User (TEST123)." in lines
    assert not any(ln.startswith("Logged in as ") for ln in lines)
    assert "Remove the saved login with `python -m tradesmart logout --sandbox`." in out.out
    _assert_no_sandbox_secrets(out.out + out.err)


def test_sandbox_first_login_hint(
    no_creds_env: None,
    no_browser: list[str],
    answers: list[str],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setenv("TRADESMART_SANDBOX_APP_KEY", SANDBOX_APP_KEY)
    monkeypatch.setenv("TRADESMART_SANDBOX_SECRET_KEY", SANDBOX_SECRET)
    answers.extend(["TEST123", "test-code"])
    with respx.mock(assert_all_mocked=True) as router:
        _sandbox_gen_acs_tok(router)
        assert _cli.main(["login", "--sandbox", "--no-browser"]) == 0
    out = capsys.readouterr()
    assert SANDBOX_FIRST_LOGIN_HINT in out.out.splitlines()
    assert "No TradeSmart account yet?" not in out.out
    _assert_no_sandbox_secrets(out.out + out.err)


def test_sandbox_reads_only_sandbox_variables(
    creds_env: None,
    no_browser: list[str],
    answers: list[str],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    # Production values set, sandbox ones unset: the prompts ask; production is never used.
    prompts: list[str] = []
    hidden = {"app key": SANDBOX_APP_KEY, "secret key": SANDBOX_SECRET}

    def fake_getpass(prompt: str = "") -> str:
        prompts.append(prompt)
        label = prompt.lower().removeprefix("sandbox ")
        return next(value for name, value in hidden.items() if label.startswith(name))

    monkeypatch.setattr(_cli.getpass, "getpass", fake_getpass)
    answers.extend(["test123", "test-code"])  # the client id prompt, then the code
    with respx.mock(assert_all_mocked=True) as router:
        route = _sandbox_gen_acs_tok(router)
        assert _cli.main(["login", "--sandbox", "--no-browser", "--no-save-keys"]) == 0
    assert len(prompts) == 2
    payload = json.loads(route.calls.last.request.content.decode().split("jData=", 1)[1])
    assert payload["checksum"] == compute_checksum(SANDBOX_APP_KEY, SANDBOX_SECRET, "test-code")
    out = capsys.readouterr()
    assert f"?client_id={SANDBOX_APP_KEY}" in out.out
    assert APP_KEY not in out.out
    _assert_no_sandbox_secrets(out.out + out.err)

    # The sandbox variables set: used, no prompt.
    monkeypatch.setenv("TRADESMART_SANDBOX_CLIENT_ID", "TEST123")
    monkeypatch.setenv("TRADESMART_SANDBOX_APP_KEY", SANDBOX_APP_KEY)
    monkeypatch.setenv("TRADESMART_SANDBOX_SECRET_KEY", SANDBOX_SECRET)
    answers.append("test-code")
    with respx.mock(assert_all_mocked=True) as router:
        route = _sandbox_gen_acs_tok(router)
        assert _cli.main(["login", "--sandbox", "--no-browser"]) == 0
    assert len(prompts) == 2
    payload = json.loads(route.calls.last.request.content.decode().split("jData=", 1)[1])
    assert payload["checksum"] == compute_checksum(SANDBOX_APP_KEY, SANDBOX_SECRET, "test-code")


def test_variable_selects_sandbox(
    sandbox_creds_env: None,
    no_browser: list[str],
    answers: list[str],
    sandbox_file: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setenv("TRADESMART_ENVIRONMENT", " Sandbox ")
    assert _cli.main(["token-path"]) == 0
    assert capsys.readouterr().out.strip() == str(sandbox_file)
    answers.append("test-code")
    with respx.mock(assert_all_mocked=True) as router:
        _sandbox_gen_acs_tok(router)
        assert _cli.main(["login", "--no-browser"]) == 0
    assert capsys.readouterr().out.splitlines()[0] == SANDBOX_FIRST_LINE
    assert json.loads(sandbox_file.read_text(encoding="utf-8"))["environment"] == "sandbox"
    assert _cli.main(["logout"]) == 0
    assert not sandbox_file.exists()


def test_variable_production_keeps_production(
    _no_saved_login: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("TRADESMART_ENVIRONMENT", "production")
    assert _cli.main(["token-path"]) == 0
    assert capsys.readouterr().out.strip() == str(_no_saved_login)


@pytest.mark.parametrize("command", ["login", "token-path", "logout"])
@pytest.mark.parametrize("value", ["uat", "sandbox1", "prod"])
def test_bad_environment_variable_exit_2(
    command: str,
    value: str,
    creds_env: None,
    no_browser: list[str],
    _no_saved_login: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    before = _login_file(_no_saved_login, None)
    monkeypatch.setenv("TRADESMART_ENVIRONMENT", value)
    with respx.mock(assert_all_mocked=True, assert_all_called=False) as router:
        assert _cli.main([command]) == 2
    assert not router.calls
    assert not no_browser
    assert _no_saved_login.read_bytes() == before
    out = capsys.readouterr()
    assert "TRADESMART_ENVIRONMENT must be 'production' or 'sandbox'" in out.err
    assert out.out == ""


@pytest.mark.parametrize("command", ["login", "token-path", "logout"])
def test_flag_with_production_variable_exit_2(
    command: str,
    creds_env: None,
    sandbox_creds_env: None,
    no_browser: list[str],
    sandbox_file: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    before = _login_file(sandbox_file, "sandbox")
    monkeypatch.setenv("TRADESMART_ENVIRONMENT", "Production")
    with respx.mock(assert_all_mocked=True, assert_all_called=False) as router:
        assert _cli.main([command, "--sandbox"]) == 2
    assert not router.calls
    assert not no_browser
    assert sandbox_file.read_bytes() == before
    out = capsys.readouterr()
    assert out.err.strip() == (
        "--sandbox conflicts with TRADESMART_ENVIRONMENT=production; remove one"
    )
    assert out.out == ""


@pytest.mark.parametrize("where", ["copied-to-sandbox-file", "token-file-option"])
def test_login_sandbox_refuses_production_file(
    where: str,
    sandbox_creds_env: None,
    no_browser: list[str],
    sandbox_file: Path,
    _no_saved_login: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    # A copy of token.json saved as sandbox-token.json, or --token-file naming token.json.
    target = sandbox_file if where == "copied-to-sandbox-file" else _no_saved_login
    before = _login_file(target, None)
    args = ["login", "--sandbox", "--no-browser"]
    if where == "token-file-option":
        args += ["--token-file", str(target)]
    with respx.mock(assert_all_mocked=True, assert_all_called=False) as router:
        _sandbox_gen_acs_tok(router)
        assert _cli.main(args) == 2  # no prompt reached: `answers` is not even installed
    assert not router.calls
    assert not no_browser
    assert target.read_bytes() == before
    out = capsys.readouterr()
    assert out.err.strip() == (
        f"{target} holds a production login; use another --token-file, or remove it with: "
        f"python -m tradesmart logout --token-file {_cli._command_arg(str(target))[0]}"
    )
    assert out.out.splitlines() == [SANDBOX_FIRST_LINE]


def test_login_production_refuses_sandbox_file(
    creds_env: None,
    no_browser: list[str],
    _no_saved_login: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    before = _login_file(_no_saved_login, "sandbox")
    with respx.mock(assert_all_mocked=True, assert_all_called=False) as router:
        _gen_acs_tok(router)
        assert _cli.main(["login", "--no-browser"]) == 2
    assert not router.calls
    assert not no_browser
    assert _no_saved_login.read_bytes() == before
    out = capsys.readouterr()
    assert out.err.strip() == (
        f"{_no_saved_login} holds a sandbox login; use another --token-file, or remove it "
        "with: python -m tradesmart logout --sandbox --token-file "
        f"{_cli._command_arg(str(_no_saved_login))[0]}"
    )
    assert out.out == ""


def test_login_sandbox_saves_over_an_unreadable_environment(
    sandbox_creds_env: None,
    no_browser: list[str],
    answers: list[str],
    sandbox_file: Path,
) -> None:
    # A file whose environment cannot be read is not judged (spec 6.8).
    sandbox_file.write_text("not json", encoding="utf-8")
    answers.append("test-code")
    with respx.mock(assert_all_mocked=True) as router:
        _sandbox_gen_acs_tok(router)
        assert _cli.main(["login", "--sandbox", "--no-browser"]) == 0
    assert json.loads(sandbox_file.read_text(encoding="utf-8"))["environment"] == "sandbox"


@pytest.mark.parametrize("forget_keys", [False, True], ids=["token", "forget-keys"])
@pytest.mark.parametrize("environment", ["sandbox", "production"])
def test_logout_refuses_other_environment_file(
    environment: str,
    forget_keys: bool,
    sandbox_file: Path,
    _no_saved_login: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    # The other environment's login, reached through --token-file.
    if environment == "sandbox":
        target, held, keys_name = _no_saved_login, "production", "sandbox-credentials.json"
        before = _login_file(target, None)
    else:
        target, held, keys_name = sandbox_file, "sandbox", "credentials.json"
        before = _login_file(target, "sandbox")
    keys = target.parent / keys_name
    keys.write_text('{"version": 1, "clients": {}}', encoding="utf-8")
    args = ["logout", "--token-file", str(target)]
    args += ["--sandbox"] if environment == "sandbox" else []
    args += ["--forget-keys"] if forget_keys else []
    assert _cli.main(args) == 1
    assert target.read_bytes() == before
    assert keys.exists()  # nothing is removed, --forget-keys included
    out = capsys.readouterr()
    logout = "python -m tradesmart logout" + (" --sandbox" if held == "sandbox" else "")
    assert out.err.strip() == (
        f"{target} holds a {held} login; not removed; remove it with: {logout} --token-file "
        f"{_cli._command_arg(str(target))[0]}"
    )
    assert out.out == ""


@pytest.mark.parametrize("command", ["login", "logout"])
def test_refusals_say_to_unset_the_variable_that_chose_the_environment(
    command: str,
    sandbox_creds_env: None,
    no_browser: list[str],
    sandbox_file: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    # TRADESMART_ENVIRONMENT=sandbox chose the sandbox; the file is a production login, so the
    # removal command named is the production one, which cannot run while the variable is set.
    before = _login_file(sandbox_file, None)
    monkeypatch.setenv("TRADESMART_ENVIRONMENT", "sandbox")
    args = [command, "--no-browser"] if command == "login" else [command]
    with respx.mock(assert_all_mocked=True, assert_all_called=False) as router:
        assert _cli.main(args) == (2 if command == "login" else 1)
    assert not router.calls
    assert sandbox_file.read_bytes() == before
    err = capsys.readouterr().err.splitlines()
    removal = (
        f"remove it with: python -m tradesmart logout --token-file "
        f"{_cli._command_arg(str(sandbox_file))[0]} (unset TRADESMART_ENVIRONMENT first)"
    )
    assert err[-1].startswith(f"{sandbox_file} holds a production login; ")
    assert err[-1].endswith(removal)


@pytest.mark.parametrize("command", ["login", "logout"])
def test_refusals_after_the_flag_do_not_mention_the_variable(
    command: str,
    sandbox_creds_env: None,
    no_browser: list[str],
    sandbox_file: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _login_file(sandbox_file, None)
    args = [command, "--sandbox"] + (["--no-browser"] if command == "login" else [])
    with respx.mock(assert_all_mocked=True, assert_all_called=False):
        assert _cli.main(args) in (1, 2)
    assert "TRADESMART_ENVIRONMENT" not in capsys.readouterr().err


@pytest.mark.parametrize("command", ["login", "logout"])
def test_refusals_after_the_flag_with_the_variable_set_say_to_unset_it(
    command: str,
    sandbox_creds_env: None,
    no_browser: list[str],
    sandbox_file: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    # --sandbox decided, but TRADESMART_ENVIRONMENT=sandbox is set: the production logout the
    # refusal names would still run in the sandbox, so it says to unset the variable first. The
    # variable did not choose the sandbox, so there is no variable note.
    _login_file(sandbox_file, None)
    monkeypatch.setenv("TRADESMART_ENVIRONMENT", " Sandbox ")
    args = [command, "--sandbox"] + (["--no-browser"] if command == "login" else [])
    with respx.mock(assert_all_mocked=True, assert_all_called=False):
        assert _cli.main(args) == (2 if command == "login" else 1)
    out, err = capsys.readouterr()
    arg = _cli._command_arg(str(sandbox_file))[0]
    expected = (
        f"remove it with: python -m tradesmart logout --token-file {arg}"
        " (unset TRADESMART_ENVIRONMENT first)"
    )
    assert err.strip().endswith(expected)
    assert _environments.VARIABLE_NOTE not in out + err


def test_production_refusals_by_the_production_variable_say_to_unset_it(
    creds_env: None,
    no_browser: list[str],
    _no_saved_login: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    # TRADESMART_ENVIRONMENT=production decided; the sandbox command it names needs --sandbox,
    # which is refused while the variable says production.
    _login_file(_no_saved_login, "sandbox")
    monkeypatch.setenv("TRADESMART_ENVIRONMENT", "production")
    assert _cli.main(["logout"]) == 1
    assert capsys.readouterr().err.strip().endswith(" (unset TRADESMART_ENVIRONMENT first)")


def test_logout_sandbox_removes_only_the_sandbox_file(
    sandbox_file: Path, _no_saved_login: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    production = _login_file(_no_saved_login, None)
    _login_file(sandbox_file, "sandbox")
    assert _cli.main(["logout", "--sandbox"]) == 0
    assert not sandbox_file.exists()
    assert _no_saved_login.read_bytes() == production
    assert f"Removed the saved login at {sandbox_file}." in capsys.readouterr().out


def test_logout_removes_a_file_whose_environment_cannot_be_read(
    sandbox_file: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    sandbox_file.write_text('{"environment": "uat"}', encoding="utf-8")
    assert _cli.main(["logout", "--sandbox"]) == 0
    assert not sandbox_file.exists()


def test_production_logout_removes_a_copied_production_login_at_the_sandbox_path(
    sandbox_file: Path, _no_saved_login: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    # The way out the sandbox guide gives for a copied token.json: the production logout with
    # --token-file naming the copy (a production login) removes it; the real token.json stays.
    production = _login_file(_no_saved_login, None)
    _login_file(sandbox_file, None)
    assert _cli.main(["logout", "--token-file", str(sandbox_file)]) == 0
    assert not sandbox_file.exists()
    assert _no_saved_login.read_bytes() == production


@pytest.mark.skipif(os.name == "nt", reason="file modes are POSIX")
@pytest.mark.parametrize("environment", ["sandbox", "production"])
def test_loose_mode_file_of_the_other_environment_is_judged(
    environment: str,
    sandbox_creds_env: None,
    creds_env: None,
    no_browser: list[str],
    sandbox_file: Path,
    _no_saved_login: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    # A 0644 login of the other environment: login refuses to save over it, logout keeps it.
    if environment == "sandbox":
        target, held = sandbox_file, "production"
        before = _login_file(target, None)
        flag = ["--sandbox"]
    else:
        target, held = _no_saved_login, "sandbox"
        before = _login_file(target, "sandbox")
        flag = []
    target.chmod(0o644)
    with respx.mock(assert_all_mocked=True, assert_all_called=False) as router:
        assert _cli.main(["login", *flag, "--no-browser", "--token-file", str(target)]) == 2
    assert not router.calls
    assert _cli.main(["logout", *flag, "--token-file", str(target)]) == 1
    assert target.read_bytes() == before
    assert f"{target} holds a {held} login; not removed" in capsys.readouterr().err


def _call_within(seconds: float, call: Callable[[], object]) -> tuple[bool, dict[str, object]]:
    """Run ``call`` in a thread; ``(finished, outcome)`` after at most ``seconds``."""
    outcome: dict[str, object] = {}

    def run() -> None:
        try:
            outcome["value"] = call()
        except BaseException as exc:  # reported to the test
            outcome["error"] = exc

    worker = threading.Thread(target=run, daemon=True)
    worker.start()
    worker.join(seconds)
    return not worker.is_alive(), outcome


@pytest.fixture
def fifo(tmp_path: Path) -> Iterator[Path]:
    """A FIFO named like a token file; a reader left blocked on it is released afterwards."""
    if not hasattr(os, "mkfifo"):
        pytest.skip("no FIFOs on this platform")
    path = tmp_path / "fifo" / "sandbox-token.json"
    path.parent.mkdir()
    os.mkfifo(path)
    yield path
    with contextlib.suppress(OSError):
        os.close(os.open(path, os.O_WRONLY | os.O_NONBLOCK))


class _Reached(Exception):
    """The login went on past the file-environment judge."""


def test_login_sandbox_does_not_block_on_a_fifo_token_file(
    fifo: Path, sandbox_creds_env: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    def reached(*_args: object) -> None:
        raise _Reached

    monkeypatch.setattr(_cli, "_other_environment_keys", reached)
    finished, outcome = _call_within(
        5, lambda: _cli.main(["login", "--sandbox", "--no-browser", "--token-file", str(fifo)])
    )
    assert finished, "login blocked on the FIFO"
    assert isinstance(outcome.get("error"), _Reached)  # not judged; the next step was reached


def test_logout_does_not_block_on_a_fifo_token_file(fifo: Path) -> None:
    finished, _outcome = _call_within(5, lambda: _cli.main(["logout", "--token-file", str(fifo)]))
    assert finished, "logout blocked on the FIFO"


def test_sandbox_token_file_hint_names_sandbox_variable(
    sandbox_creds_env: None,
    no_browser: list[str],
    answers: list[str],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setattr(_cli._token_store, "_os_name", lambda: "posix")
    target = tmp_path / "custom" / "sandbox-login.json"
    answers.append("test-code")
    with respx.mock(assert_all_mocked=True) as router:
        _sandbox_gen_acs_tok(router)
        assert _cli.main(["login", "--sandbox", "--no-browser", "--token-file", str(target)]) == 0
    assert json.loads(target.read_text(encoding="utf-8"))["environment"] == "sandbox"
    out = capsys.readouterr()
    assert f"export TRADESMART_SANDBOX_TOKEN_FILE='{target}'" in out.out
    assert "TRADESMART_TOKEN_FILE" not in out.out
    logout = f"`python -m tradesmart logout --sandbox --token-file '{target}'`."
    assert f"Remove the saved login with {logout}" in out.out
    _assert_no_sandbox_secrets(out.out + out.err)


def test_sandbox_windows_hints_name_sandbox_variable(
    sandbox_creds_env: None,
    no_browser: list[str],
    answers: list[str],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setattr(_cli._token_store, "_os_name", lambda: "nt")
    target = tmp_path / "sandbox-login.json"
    answers.append("test-code")
    with respx.mock(assert_all_mocked=True) as router:
        _sandbox_gen_acs_tok(router)
        assert _cli.main(["login", "--sandbox", "--no-browser", "--token-file", str(target)]) == 0
    out = capsys.readouterr().out
    assert f"$env:TRADESMART_SANDBOX_TOKEN_FILE = '{target}'" in out
    assert f'set "TRADESMART_SANDBOX_TOKEN_FILE={target}"' in out
    assert "TRADESMART_TOKEN_FILE" not in out


def test_sandbox_failure_hints_name_the_sandbox_command(
    sandbox_creds_env: None,
    no_browser: list[str],
    answers: list[str],
    capsys: pytest.CaptureFixture[str],
) -> None:
    answers.append("")  # no code pasted
    assert _cli.main(["login", "--sandbox", "--no-browser"]) == 1
    err = capsys.readouterr().err
    assert f"run `{SANDBOX_LOGIN}` again" in err


def test_sandbox_unwritable_token_file_hint_names_the_sandbox_command(
    sandbox_creds_env: None,
    no_browser: list[str],
    answers: list[str],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    def fail(*args: Any, **kwargs: Any) -> Path:
        raise PermissionError(errno.EACCES, "Permission denied")

    monkeypatch.setattr(_cli._token_store, "save", fail)
    answers.append("test-code")
    with respx.mock(assert_all_mocked=True) as router:
        _sandbox_gen_acs_tok(router)
        assert _cli.main(["login", "--sandbox", "--no-browser"]) == 1
    out = capsys.readouterr()
    assert f"run `{SANDBOX_LOGIN}` again" in out.err
    _assert_no_sandbox_secrets(out.out + out.err)


def test_sandbox_busy_port_hint_names_the_sandbox_command(
    sandbox_creds_env: None,
    no_browser: list[str],
    answers: list[str],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setattr(
        _cli, "_CallbackServer", _failing_server(OSError(errno.EADDRINUSE, "in use"))
    )
    answers.append("test-code")
    with respx.mock(assert_all_mocked=True) as router:
        _sandbox_gen_acs_tok(router)
        assert _cli.main(["login", "--sandbox"]) == 0
    assert f"run `{SANDBOX_LOGIN}` again" in capsys.readouterr().err


def test_token_path_sandbox_with_only_the_production_file_variable_set(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    # Only TRADESMART_TOKEN_FILE is set: the sandbox keeps its own default name beside the
    # per-user default, never the production variable's file.
    monkeypatch.delenv("TRADESMART_SANDBOX_TOKEN_FILE")
    monkeypatch.setattr(_cli._token_store, "_os_name", lambda: "posix")
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
    assert _cli.main(["token-path", "--sandbox"]) == 0
    printed = capsys.readouterr().out.strip()
    assert printed == str(tmp_path / "tradesmart" / "sandbox-token.json")
    assert printed != os.environ["TRADESMART_TOKEN_FILE"]


def test_sandbox_login_with_only_the_production_file_variable_set_leaves_it_untouched(
    sandbox_creds_env: None,
    no_browser: list[str],
    answers: list[str],
    _no_saved_login: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    before = _login_file(_no_saved_login, None)
    monkeypatch.delenv("TRADESMART_SANDBOX_TOKEN_FILE")
    monkeypatch.setattr(_cli._token_store, "_os_name", lambda: "posix")
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
    answers.append("test-code")
    with respx.mock(assert_all_mocked=True) as router:
        _sandbox_gen_acs_tok(router)
        assert _cli.main(["login", "--sandbox", "--no-browser", "--no-save-keys"]) == 0
    assert _no_saved_login.read_bytes() == before
    saved = tmp_path / "tradesmart" / "sandbox-token.json"
    assert json.loads(saved.read_text(encoding="utf-8"))["environment"] == "sandbox"


# --- guidance between the environments (spec 6.6 and 6.8) ---------------------------------------

VARIABLE_NOTE = (
    "(selected by TRADESMART_ENVIRONMENT=sandbox; unset it, or set it to production, "
    "for your live account)"
)


def test_login_says_the_variable_chose_the_sandbox(
    sandbox_creds_env: None,
    no_browser: list[str],
    answers: list[str],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setenv("TRADESMART_ENVIRONMENT", "sandbox")
    answers.append("test-code")
    with respx.mock(assert_all_mocked=True) as router:
        _sandbox_gen_acs_tok(router)
        assert _cli.main(["login", "--no-browser"]) == 0
    lines = capsys.readouterr().out.splitlines()
    assert lines[:2] == [SANDBOX_FIRST_LINE, VARIABLE_NOTE]


def test_login_with_the_flag_gets_no_variable_note(
    sandbox_creds_env: None,
    no_browser: list[str],
    answers: list[str],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setenv("TRADESMART_ENVIRONMENT", "sandbox")  # the flag decides as well
    answers.append("test-code")
    with respx.mock(assert_all_mocked=True) as router:
        _sandbox_gen_acs_tok(router)
        assert _cli.main(["login", "--sandbox", "--no-browser"]) == 0
    out = capsys.readouterr()
    assert VARIABLE_NOTE not in out.out + out.err


@pytest.mark.parametrize("command", ["token-path", "logout"])
def test_token_path_and_logout_say_the_variable_chose_the_sandbox_on_stderr(
    command: str,
    sandbox_file: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setenv("TRADESMART_ENVIRONMENT", "sandbox")
    assert _cli.main([command]) == 0
    out = capsys.readouterr()
    assert out.err.splitlines() == [VARIABLE_NOTE]
    if command == "token-path":
        assert out.out == f"{sandbox_file}\n"  # stdout stays the bare path
    else:
        assert out.out == f"No saved login at {sandbox_file}.\n"


@pytest.mark.parametrize("command", ["token-path", "logout"])
def test_token_path_and_logout_without_the_variable_print_no_note(
    command: str, sandbox_file: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert _cli.main([command, "--sandbox"]) == 0
    assert capsys.readouterr().err == ""


def test_sandbox_login_says_what_makes_from_env_use_it(
    sandbox_creds_env: None,
    no_browser: list[str],
    answers: list[str],
    sandbox_file: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    answers.append("test-code")
    with respx.mock(assert_all_mocked=True) as router:
        _sandbox_gen_acs_tok(router)
        assert _cli.main(["login", "--sandbox", "--no-browser"]) == 0
    assert (
        f"Saved to {sandbox_file}; TradeSmart.from_env() uses it when the config sets "
        "environment sandbox or TRADESMART_ENVIRONMENT=sandbox."
    ) in capsys.readouterr().out.splitlines()


def test_sandbox_login_to_another_file_says_what_makes_from_env_use_it(
    sandbox_creds_env: None,
    no_browser: list[str],
    answers: list[str],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setattr(_cli._token_store, "_os_name", lambda: "posix")
    target = tmp_path / "custom" / "sandbox-login.json"
    answers.append("test-code")
    with respx.mock(assert_all_mocked=True) as router:
        _sandbox_gen_acs_tok(router)
        assert _cli.main(["login", "--sandbox", "--no-browser", "--token-file", str(target)]) == 0
    assert (
        f"Saved to {target}. For TradeSmart.from_env() to use this file when the config sets "
        "environment sandbox or TRADESMART_ENVIRONMENT=sandbox, set "
        "TRADESMART_SANDBOX_TOKEN_FILE in the environment of your scripts:"
    ) in capsys.readouterr().out.splitlines()


def test_production_login_saved_line_is_unchanged(
    creds_env: None,
    no_browser: list[str],
    answers: list[str],
    _no_saved_login: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    answers.append("test-code")
    with respx.mock(assert_all_mocked=True) as router:
        _gen_acs_tok(router)
        assert _cli.main(["login", "--no-browser"]) == 0
    out = capsys.readouterr()
    assert f"Saved to {_no_saved_login}; TradeSmart.from_env() uses it." in out.out.splitlines()
    assert "sandbox" not in (out.out + out.err).lower()


def test_sandbox_prompts_say_sandbox_and_name_the_ignored_production_variables(
    creds_env: None,
    no_browser: list[str],
    answers: list[str],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    visible: list[str] = []
    hidden: list[str] = []
    values = {"Sandbox app key: ": SANDBOX_APP_KEY, "Sandbox secret key: ": SANDBOX_SECRET}

    def fake_input(prompt: str = "") -> str:
        visible.append(prompt)
        return "TEST123" if prompt == "Sandbox client id: " else "test-code"

    def fake_getpass(prompt: str = "") -> str:
        hidden.append(prompt)
        return values[prompt]

    monkeypatch.setattr("builtins.input", fake_input)
    monkeypatch.setattr(_cli.getpass, "getpass", fake_getpass)
    with respx.mock(assert_all_mocked=True) as router:
        _sandbox_gen_acs_tok(router)
        assert _cli.main(["login", "--sandbox", "--no-browser", "--no-save-keys"]) == 0
    assert visible[0] == "Sandbox client id: "
    assert hidden == ["Sandbox app key: ", "Sandbox secret key: "]
    out = capsys.readouterr()
    for name in ("CLIENT_ID", "APP_KEY", "SECRET_KEY"):
        line = f"TRADESMART_{name} is ignored in the sandbox; set TRADESMART_SANDBOX_{name}"
        assert line in out.err.splitlines()
    _assert_no_sandbox_secrets(out.out + out.err)
    assert APP_KEY not in out.out + out.err


def test_ignored_variable_notes_skip_values_given_another_way(
    creds_env: None,
    no_browser: list[str],
    answers: list[str],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    # The client id comes from its flag, the App Key from its flag, the Secret key from its
    # sandbox variable: nothing is ignored, so no note.
    monkeypatch.setenv("TRADESMART_SANDBOX_SECRET_KEY", SANDBOX_SECRET)
    answers.append("test-code")
    with respx.mock(assert_all_mocked=True) as router:
        _sandbox_gen_acs_tok(router)
        args = ["login", "--sandbox", "--no-browser", "--no-save-keys", "--client-id", "TEST123"]
        assert _cli.main([*args, "--app-key", SANDBOX_APP_KEY]) == 0
    assert "is ignored in the sandbox" not in capsys.readouterr().err


def test_production_prompts_are_unchanged(
    no_creds_env: None,
    no_browser: list[str],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    visible: list[str] = []
    hidden: list[str] = []
    monkeypatch.setattr(
        "builtins.input",
        lambda prompt="": visible.append(prompt) or ("TEST123" if not visible[1:] else "code"),
    )
    monkeypatch.setattr(
        _cli.getpass, "getpass", lambda prompt="": hidden.append(prompt) or "synthetic-key"
    )
    with respx.mock(assert_all_mocked=True) as router:
        _gen_acs_tok(router)
        _cli.main(["login", "--no-browser", "--no-save-keys"])
    assert visible[0] == "Client id: "
    assert hidden == ["App key: ", "Secret key: "]
    assert "is ignored" not in capsys.readouterr().err


def test_ignored_key_lines_print_right_before_each_key_prompt(
    creds_env: None,
    no_browser: list[str],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    # The client id line comes before the first prompt; each key line right before that key's
    # prompt, so it is shown only when the key is really asked for.
    seen: dict[str, str] = {}
    values = {"Sandbox app key: ": SANDBOX_APP_KEY, "Sandbox secret key: ": SANDBOX_SECRET}

    def fake_input(prompt: str = "") -> str:
        seen[prompt] = capsys.readouterr().err
        return "TEST123" if prompt == "Sandbox client id: " else "test-code"

    def fake_getpass(prompt: str = "") -> str:
        seen[prompt] = capsys.readouterr().err
        return values[prompt]

    monkeypatch.setattr("builtins.input", fake_input)
    monkeypatch.setattr(_cli.getpass, "getpass", fake_getpass)
    with respx.mock(assert_all_mocked=True) as router:
        _sandbox_gen_acs_tok(router)
        assert _cli.main(["login", "--sandbox", "--no-browser", "--no-save-keys"]) == 0
    line = "TRADESMART_{0} is ignored in the sandbox; set TRADESMART_SANDBOX_{0}".format
    assert seen["Sandbox client id: "].splitlines() == [line("CLIENT_ID")]
    assert seen["Sandbox app key: "].splitlines() == [line("APP_KEY")]
    assert seen["Sandbox secret key: "].splitlines() == [line("SECRET_KEY")]


def test_saved_sandbox_keys_print_no_ignored_key_lines(
    creds_env: None,
    no_browser: list[str],
    answers: list[str],
    sandbox_file: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    # TRADESMART_APP_KEY and TRADESMART_SECRET_KEY are set (creds_env), but the saved sandbox
    # keys supply both: nothing is asked for, so no line tells the user to set a variable.
    from tradesmart import _key_store

    keys_path = _cli._keys_file(sandbox_file, "sandbox")
    _key_store.put(keys_path, "TEST123", app_key=SANDBOX_APP_KEY, secret_key=SANDBOX_SECRET)
    answers.append("test-code")
    with respx.mock(assert_all_mocked=True) as router:
        _sandbox_gen_acs_tok(router)
        args = ["login", "--sandbox", "--no-browser", "--client-id", "TEST123"]
        assert _cli.main(args) == 0
    err = capsys.readouterr().err
    assert "TRADESMART_APP_KEY is ignored" not in err
    assert "TRADESMART_SECRET_KEY is ignored" not in err


@pytest.fixture
def windows_quoting(monkeypatch: pytest.MonkeyPatch) -> None:
    """The Windows quoting branch (seam), so a path with ``$`` is quoted for PowerShell only."""
    monkeypatch.setattr(_cli._token_store, "_os_name", lambda: "nt")


@pytest.mark.parametrize("variable", [None, "production"])
def test_refusals_mark_a_powershell_only_path(
    variable: str | None,
    creds_env: None,
    no_browser: list[str],
    tmp_path: Path,
    windows_quoting: None,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    target = tmp_path / "a$b" / "token.json"
    _login_file(target, "sandbox")
    if variable is not None:
        monkeypatch.setenv("TRADESMART_ENVIRONMENT", variable)
    arg, powershell_only = _cli._command_arg(str(target))
    assert powershell_only
    suffix = " (unset TRADESMART_ENVIRONMENT first)" if variable else ""
    for command, code in (("login", 2), ("logout", 1)):
        args = [command, "--token-file", str(target)]
        with respx.mock(assert_all_mocked=True, assert_all_called=False):
            assert _cli.main(args) == code
        err = capsys.readouterr().err.strip()
        assert err.endswith(
            f"python -m tradesmart logout --sandbox --token-file {arg} (PowerShell){suffix}"
        )


def test_forget_hints_mark_a_powershell_only_path(
    windows_quoting: None, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    target = tmp_path / "a$b" / "token.json"
    forget = _cli._forget_command("python -m tradesmart", target)
    arg = _cli._command_arg(str(target))[0]
    assert forget == f"python -m tradesmart logout --token-file {arg} --forget-keys"
    keys = _cli._Keys("k", "s", _cli._SAVED, _cli._SAVED)
    _cli._saved_keys_hint(keys, "TEST123", tmp_path / "credentials.json", forget)
    err = capsys.readouterr().err
    assert f"`{forget} --client-id TEST123` (PowerShell) and log in again." in err


def test_forget_hints_without_powershell_only_quoting_have_no_mark(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    forget = _cli._forget_command("python -m tradesmart", tmp_path / "token.json")
    keys = _cli._Keys("k", "s", _cli._SAVED, _cli._SAVED)
    _cli._saved_keys_hint(keys, "TEST123", tmp_path / "credentials.json", forget)
    assert "(PowerShell)" not in capsys.readouterr().err


def test_sandbox_messages_about_the_token_file_name_only_the_sandbox_variable(
    sandbox_creds_env: None,
    no_browser: list[str],
    answers: list[str],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    # In the sandbox every message about the token file's path names
    # TRADESMART_SANDBOX_TOKEN_FILE, never the production variable.
    monkeypatch.setattr(_cli._token_store, "_os_name", lambda: "posix")
    target = tmp_path / "custom" / "sandbox-login.json"
    answers.append("test-code")
    with respx.mock(assert_all_mocked=True) as router:
        _sandbox_gen_acs_tok(router)
        assert _cli.main(["login", "--sandbox", "--no-browser", "--token-file", str(target)]) == 0
    assert _cli.main(["token-path", "--sandbox", "--token-file", str(target)]) == 0
    assert _cli.main(["logout", "--sandbox", "--token-file", str(target)]) == 0
    out = capsys.readouterr()
    text = out.out + out.err
    assert "TRADESMART_SANDBOX_TOKEN_FILE" in text
    assert "TRADESMART_TOKEN_FILE" not in text
