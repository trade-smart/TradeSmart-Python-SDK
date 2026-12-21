# Troubleshooting

Common problems with the `tradesmart` Python SDK and how to fix them. Every SDK error is a
subclass of `TradeSmartError`; catch that (not only `APIError`) to also handle network failures,
timeouts and unreadable responses. Code blocks are *illustrative*.

## Login and access

| Symptom | Cause and fix |
|---|---|
| `ConfigurationError: ... run python -m tradesmart login` from `TradeSmart.from_env()` | No usable saved login: never logged in, logged in for another client id (`TRADESMART_CLIENT_ID` differs), or the token file is unsafe (on Linux/macOS it must be readable only by you: `chmod 600`). The message says which. Run `python -m tradesmart login`. A sandbox client (the message names `TRADESMART_SANDBOX_CLIENT_ID` and `sandbox-token.json`) needs `python -m tradesmart login --sandbox`; see [Sandbox](#sandbox) below. |
| `ConfigurationError: TRADESMART_ACCESS_TOKEN is set but TRADESMART_CLIENT_ID is not` | A token from the environment is never paired with the saved login's client id. Set both variables, or unset `TRADESMART_ACCESS_TOKEN` to use the saved login. |
| `ConfigurationError: client is closed; create a new client` | The client was closed (`close()`, `aclose()` or the end of its `with` block); nothing was sent. Create a new client. |
| `AuthenticationError: No usable access token: the saved login ... expired` | TradeSmart tokens end at the next 06:00 IST. Log in again. |
| `AuthenticationError: Access token expired at …` | A running client's token passed 06:00 IST; nothing was sent. Log in again and create a new client. If the machine's clock is wrong, fix it (or `ClientConfig(check_token_expiry=False)` lets the server decide). |
| `AuthenticationError: ... Session Expired : Invalid Session Key` | The server refused the token (expired or replaced by a newer login). Log in again. |
| HTTP **403** / `AuthenticationError` on every call although the token is fresh | Compare the machine's public IP with the **Primary** and **Secondary Static IP** of your app on the API Dashboard of the TradeSmart web platform (TradeSmart's documentation does not say which status an unregistered IP receives). An IPv6 machine: use an IPv4 static IP for now (TradeSmart serves IPv6 on a separate domain that is not yet published). The registered IP can be changed at most **2 times per day**; plan for cloud hosts, VPNs and dynamic IPs. In the sandbox, the IP must be registered on the sandbox App Key (created in the sandbox web terminal), not on the production one. |
| The login command waits and then asks for a code | No redirect reached `http://127.0.0.1:8080/callback`: no browser on this machine, or your app's Redirect URL is different. Paste the address the browser ended on (or its `code`). Use `--port N` if you registered another port; `--no-browser` on a server. In a Docker container the redirect reaches your machine, not the container, unless you publish the port: from a clone of the SDK repository, in `sdk-python`, run `docker compose run --rm --service-ports login --client-id YOUR_CLIENT_ID` and open the URL it prints in your browser (the warning about `0.0.0.0` is expected there); in your own image, `docker run --rm -it -p 127.0.0.1:8080:8080 YOUR_IMAGE python -m tradesmart login --listen-host 0.0.0.0` ([Authentication](authentication.md#no-browser-another-port-or-docker)). |
| The login command says the callback port is already in use | Another program holds the port (8080 by default). The login command says so at once, opens no browser and asks for the code to be pasted (the whole address the browser ended on, or its `code`). Free the port, or pass `--port N` (the Redirect URL must then be `http://127.0.0.1:N/callback`). |
| `Login failed: GenAcsTok ... restart the login` | The one-time code was used, expired, or its outcome is unknown. Run `python -m tradesmart login` again (a code never works twice). |
| `This login belongs to account X, not Y - nothing was saved.` | The browser was logged in to another TradeSmart account. Log out of TradeSmart in the browser, then log in again with the right account. |
| `NetworkError` naming `ResponseTooLarge` | A response body passed the 32 MiB cap; it was not retried. Narrow the request (a shorter range or fewer symbols). |
| `RequestTimeoutError` after about 60 s although each read is quick | The whole response passed its total deadline of 6 × `read_timeout` (60 s at the default 10 s), counted per attempt. Read calls are retried (`max_retries`, default 2), so a read can take about three times as long; an order call is never retried. Raise `read_timeout` or narrow the request. |
| `ResponseParseError` "script master download is too large (over N bytes)" | The script master download passed 256 MiB. Nothing was saved. |
| `ResponseParseError` "script master zip member is too large to unpack (over N bytes)" or "script master response is not a valid zip file" | A zip member is declared over 512 MiB, or the zip's sizes do not match its content. Nothing was unpacked; try again later. |
| Logged in with `--token-file PATH`, but `from_env()` does not find it | Set `TRADESMART_TOKEN_FILE` to that path in your scripts' environment; the login command prints the command for your shell, with the path quoted. `python -m tradesmart logout --token-file PATH` removes that file. |

## Sandbox

See [The sandbox](sandbox.md) for the switch, the login and the files.

| Symptom | Cause and fix |
|---|---|
| `ConfigurationError: TRADESMART_ENVIRONMENT must be 'production' or 'sandbox'` | The variable holds another value (`uat`, `prod`, a typo). Set it to `sandbox` or `production`, or unset it (unset means production). |
| `ConfigurationError: TRADESMART_ENVIRONMENT=... conflicts with the config's environment '...'; remove one` | The config names one environment and the variable the other. Nothing was sent. Usually a leftover `TRADESMART_ENVIRONMENT` in a profile, `.env` file or job: unset it, or remove `environment` from the config. |
| `ConfigurationError: environment must be 'production' or 'sandbox'` | `ClientConfig(environment=...)` takes exactly `"production"` or `"sandbox"` (lower case, no spaces). |
| `ConfigurationError: environment 'sandbox' cannot use the production host in base_url` (or `ws_url`, `authorize_url`; also "a non-ASCII host" or "an encoded host") | A sandbox config holds an address set by hand. Remove `base_url`, `ws_url` and `authorize_url` from the config: the switch fills in the sandbox addresses. |
| `... the saved login at PATH is for production; log in with: python -m tradesmart login --sandbox` (or `is for the sandbox`) | The token file holds the other environment's login, for example `token.json` copied to `sandbox-token.json`, or a token-file variable pointing at the other file. Remove the copy with the logout of its own environment (`python -m tradesmart logout --token-file PATH` for a production login, add `--sandbox` for a sandbox one, with `TRADESMART_ENVIRONMENT` unset), or point the variable at the right file, then log in again. |
| `PATH holds a production login; use another --token-file, or remove it with: python -m tradesmart logout --token-file PATH` (exit 2) or `PATH holds a sandbox login; not removed; remove it with: python -m tradesmart logout --sandbox --token-file PATH` (exit 1) | The login or logout command refused to overwrite or remove the other environment's login. Run the command it names (that environment's own logout removes the file), or use another `--token-file`. A command marked `(PowerShell)` works only in PowerShell (its path is quoted for PowerShell). When the message ends with `(unset TRADESMART_ENVIRONMENT first)`, the variable is set in this shell and keeps the named command from running: unset it first. |
| A line `(selected by TRADESMART_ENVIRONMENT=sandbox; unset it, or set it to production, for your live account)` from the login, logout or token-path command, or at the end of a `from_env()` error | `TRADESMART_ENVIRONMENT=sandbox` is set where the command or program runs, so it uses the sandbox. Unset it (or set it to `production`) for your live account. |
| `TRADESMART_CLIENT_ID is ignored in the sandbox; set TRADESMART_SANDBOX_CLIENT_ID` (also the App Key and Secret Key, each right before it is asked for) | A sandbox login reads only the `TRADESMART_SANDBOX_*` variables (and the saved sandbox keys), so it asks for the value. Set the sandbox variable, or pass `--client-id` / `--app-key`; after a login that saves the sandbox keys, the key lines do not come back. |
| `... (a sandbox login exists at PATH; for the sandbox set environment sandbox or TRADESMART_ENVIRONMENT=sandbox)` (or `... set environment sandbox in the config)` when the config says `production`) | The program built a production client and the only saved login is the sandbox one. Build it with `ClientConfig(environment="sandbox")`, or (when the config does not name the environment) set `TRADESMART_ENVIRONMENT=sandbox` where it runs; for production, run `python -m tradesmart login`. |
| `AuthenticationError: ... (this client: sandbox, HOST)` or `... (this stream: production, HOST)` | The server refused the login; the note names the environment and host the client or stream used. If they are not the ones you meant, check `environment` and `TRADESMART_ENVIRONMENT`; otherwise log in again for that environment. |
| WARNING `environment 'production' uses the sandbox host in base_url; for the sandbox set environment sandbox; for production build the client from a default config, not from a sandbox client's config` (or `ws_url`, `authorize_url`) | A production client has a sandbox address: built from a sandbox client's `config`, or with sandbox addresses typed by hand. It sends your production login to the sandbox. For the sandbox, remove the addresses and set `environment="sandbox"`; for production, build it from a default `ClientConfig()`. |
| `--sandbox conflicts with TRADESMART_ENVIRONMENT=production; remove one` (exit 2) | Drop `--sandbox` or unset the variable. |
| The login prints `SANDBOX: logging in to the TradeSmart sandbox (UAT)...` without `--sandbox` | `TRADESMART_ENVIRONMENT=sandbox` is set in this shell; the login, logout and token-path commands follow it. Unset it (or set it to `production`) for your live account. |
| `ConfigurationError: TRADESMART_SANDBOX_CLIENT_ID is not set ...` although `TRADESMART_CLIENT_ID` is set | The client is a sandbox client, which reads only the `TRADESMART_SANDBOX_*` variables and `sandbox-token.json`. Run `python -m tradesmart login --sandbox`, or, if you meant production, unset `TRADESMART_ENVIRONMENT`. |
| `ConfigurationError: TRADESMART_CLIENT_ID is not set and there is no saved login at .../token.json` right after `python -m tradesmart login --sandbox` | The program built a production client (the message then ends with `(a sandbox login exists at ...)`). Build it with `ClientConfig(environment="sandbox")`, or set `TRADESMART_ENVIRONMENT=sandbox` where it runs. |
| A program reports `production` although you set `TRADESMART_ENVIRONMENT=sandbox` | The variable is not set where the program runs (another terminal, an IDE, a scheduled job), its name is misspelled, or the installed version is older than 2.5.0. Name the environment in the config instead. |
| `APIError` on quotes in the sandbox saying a limit of 120 is exceeded | The sandbox allows fewer quote calls a minute than the SDK's own limiter. Slow down; see [How the sandbox differs](sandbox.md#how-the-sandbox-differs). |

## Orders

| Symptom | Cause and fix |
|---|---|
| `RequestValidationError` | The order broke a rule (e.g. `LIMIT` without `price`, `trigger_price` on a `LIMIT`); nothing was sent. `exc.errors` lists the problems. See [validation](orders.md#validation-before-sending). |
| `OrderRejectedError` | TradeSmart or the exchange refused the request; read `exc.emsg` (insufficient funds, price outside the band, market closed, `MKT` not allowed for API orders, …). Fix the request — retrying will not help. |
| `OrderRejectedError` "CTCLID not assigned" on an `MCX` order | MCX orders through the API were rejected this way (or acknowledged and then `REJECTED` with that `rejreason`) before TradeSmart enabled them in December 2026. If you still see it, nothing is wrong in your code: send the order number and time to `support@tradesmartonline.in`. |
| `OrderStatusUnknownError` | The request may or may not have reached the exchange. **Do not resend.** Find the order by its tag in `orders()` (see [Recovery](orders.md#recovery-tag-every-order-never-resend-blindly)). On the first order after a long idle time, see [warm start](configuration.md#low-latency-setup). For a GTT or OCO write, look in `pending_gtts()` instead ([GTT orders](gtt.md), [OCO orders](oco.md)). |
| `OrderRejectedError` `Invalid Oi` on `modify_gtt`, `cancel_gtt`, `modify_oco` or `cancel_oco` | Seen on the sandbox (TradeSmart's test environment) when the alert was already cancelled (or no longer exists). The SDK treats it as a refusal (`OrderRejectedError`) on a modify or cancel. Read `pending_gtts()` (and `triggered_gtts()`) for the alert's current state. |
| `RequestValidationError` on `place_oco` / `modify_oco` | The OCO breaks a rule checked before sending: a BUY OCO needs the stop-loss trigger above the target trigger, a SELL OCO below it (never equal); products `CNC`, `NRML`, `CO` only. See [OCO orders](oco.md). |
| `RateLimitError` with `http_status=None` | The SDK's own limiter: an order would have waited more than 1 s, or `rate_limit_mode="raise"`. Nothing was sent; wait `exc.retry_after` seconds. |
| The order is `REJECTED` in `order_history()` although `place_order()` returned an id | `place_order()` only confirms that TradeSmart accepted the request; the exchange or risk checks can still reject it. Read `reject_reason`. |
| A symbol like `M&M-EQ` | Pass it unescaped; the SDK encodes `&`, `+` and `%`. Pre-encoding it breaks it. |

## Market data

| Symptom | Cause and fix |
|---|---|
| `historical_data()` / `daily_history()` misses today | A `date` means 00:00 IST, so `to_date=date.today()` ends at midnight. Pass `datetime.now(timezone.utc)`. |
| `RequestValidationError` about a naive datetime | Use timezone-aware datetimes (`datetime.now(timezone.utc)`). |
| Script-master columns | The layout is undocumented: inspect `rows[0].keys()` and filter with `tradesmart.instruments.find()`. |
| WARNING `using the cached script master; re-check failed: ...` | TradeSmart could not be reached while checking for a newer file; the cached file is used and checked again later. Nothing to do unless it persists. |
| `ResponseParseError: script master file ... is not valid UTF-8 text` | The cached instrument file is damaged. Delete the file named in the message and call `instruments()` (or `download_instruments()`) again. |
| `ValueError: unknown exchange ...` | Use `NSE`, `BSE`, `NFO`, `BFO`, `CDS`, `BCD` or `MCX` (any case). |

## Streaming

| Symptom | Cause and fix |
|---|---|
| `AuthenticationError: WebSocket authentication rejected (s=Not_Ok) (this stream: production, HOST)` | Wrong client id or an expired token. Terminal: log in again and create a new stream. |
| `AuthenticationError: Access token expired at …` from `connect()` / `start()` | The stream's `AccessToken` (e.g. from `TradeSmartStream.from_env()`) passed 06:00 IST; nothing was sent. Log in again and create a new stream. |
| `NetworkError: reconnect attempts exhausted` | The connection kept failing. Check connectivity and the static IP; raise `reconnect_max_attempts` (or `None`). Also check that no other stream uses the same login. |
| WARNING `WebSocket connection closed by the server (code 1000) ...`, again and again | Another stream is probably using the same login, in this program or another one: TradeSmart keeps only the newest, so the two close each other. Keep one stream per login and share its data. |
| WARNING `Stream consumer is falling behind ...` | Your callbacks are slower than the feed; price updates are being merged (order updates never are). Make callbacks faster. |
| `RequestTimeoutError: stream did not confirm the request within 10.0s ...` | The stream thread was busy; the subscription may still take effect and is restored on reconnect. |
| `SubscriptionLimitError` | More than 1,000 touchline + depth subscriptions on one stream. Unsubscribe some. |
| `TradeSmartError: stream is closed; create a new stream` | Streams are single-use. Create a new one. |

## Unexpected data

| Symptom | Cause and fix |
|---|---|
| `ResponseParseError: ... expected a JSON list but received an object` | A list endpoint answered with an object. `exc.body` holds the response (secrets masked). Please report it. |
| WARNING `Unrecognised timestamp format ...` | A timestamp in an unknown format; that attribute is `None` and the original stays in `.raw`. Please report the format shape (it contains no values). |

## Seeing what happens

*Illustrative:*

```python
import logging

logging.basicConfig(level=logging.DEBUG)  # one line per REST call, order outcomes, stream events
```

Secrets are masked in every SDK log line. See [Configuration](configuration.md#logging).

## Reporting a problem

Open an issue on the
[GitHub repository](https://github.com/trade-smart/TradeSmart-Python-SDK/issues) with the SDK version
(`python -c "import tradesmart; print(tradesmart.__version__)"`), your Python version, what you
did and the full error message. **Never include tokens, keys, codes or account details.**
Security problems: see [Versioning and support](versioning.md#reporting-bugs-and-security-issues).
Still stuck on an account or API-access problem: `support@tradesmartonline.in`. A community forum
for API users is coming soon.
