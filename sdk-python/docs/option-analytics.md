# Option Greeks and analytics

Read-only helpers for option traders. To watch a chain, use the stream; the clients' methods are
one-off reads:

| Method | What you get |
|---|---|
| `stream.option_chain(exchange, symbol, ...)` | A [live option chain](#live-option-chain-streamoption_chain) on `TradeSmartStream` or `AsyncTradeSmartStream`: rows, PCR and max pain kept current by ticks, with no REST requests |
| `option_greeks(exchange, tradingsymbol, ...)` | Implied volatility (IV), delta, gamma, theta, vega and rho of one option |
| `option_chain_snapshot(exchange, tradingsymbol, strike_price, count=25)` | Quotes for the contracts around a strike, with put-call ratio (PCR) and max pain (1 + 4 × `count` requests) |
| `buildup(exchange, token)` | Long or short buildup, unwinding or covering, from price and open-interest changes |

None of them places or changes an order. `option_greeks`, `option_chain_snapshot` and `buildup`
are on both `TradeSmart` and `AsyncTradeSmart`, with the same parameters; `await` them on the
async client.

> **The Greeks are estimates.** The SDK computes them with standard option-pricing models from
> the prices TradeSmart gives you. They are **not** exchange values, they can differ from the
> numbers other platforms show (different rate, dividend, expiry-time or future choices), and
> they must not be the only basis for a risk decision. Max pain, PCR and buildup are
> indicators, not signals to trade.

## Greeks: `option_greeks()`

*Illustrative — symbols are placeholders; copy a real option `tradingsymbol` from
`client.search_instruments()` or the script master:*

```python
from tradesmart import TradeSmart

with TradeSmart.from_env() as client:
    g = client.option_greeks("NFO", "YOUR_NFO_OPTION_SYMBOL")
    print(g.status, g.iv, g.delta, g.gamma, g.theta, g.vega, g.rho)
    print(g.model, g.underlying_tradingsymbol, g.forward, g.years_to_expiry)
```

The result is a `tradesmart.OptionGreeks` with the Greeks and every input the SDK used (option
price, underlying price, `forward`, the rate, the expiry instant), so you can explain a number.
The SDK fetches what you do not supply: the instrument list and at most two `quote()` calls (the
option and its future). The parsed instrument list is shared by every client in the process, one copy per exchange and
file, and read again only when the script-master file changes (after TradeSmart's daily refresh or
`download_instruments(force=True)`), so repeated calls do not re-parse it; `instruments()` itself
still returns a fresh list each time. Each call still makes its quotes, so for many contracts use
the bulk route in [Greeks for a whole chain](#greeks-for-a-whole-chain).

### Risk-free rate and dividend yield: the defaults and how to change them

| Setting | Default | Used by |
|---|---|---|
| `rate` | `0.065` (6.5 % a year) | both models, and the carry below |
| `dividend_yield` | `0.0` | the spot model (`spot_price=...`), and the carry when the SDK brings a future of another expiry to the option's expiry (see [Which model](#which-model-and-which-underlying)). The Black-76 formula itself does not use it: a futures price already includes dividends |

Both are annual, continuously compounded decimals (`0.065` means 6.5 %). Any number type works
(`float`, `int` or `Decimal`); a value that is not a finite number raises `ValueError` naming the
parameter before any quote is requested. **Change them on each
call** with the keyword arguments; nothing is stored on the client, so every call starts from the
defaults again:

*Illustrative:*

```python
g = client.option_greeks("NFO", "YOUR_NFO_OPTION_SYMBOL", rate=0.07)  # 7 % rate

g = client.option_greeks(
    "NFO",
    "YOUR_NFO_OPTION_SYMBOL",
    rate=0.07,
    dividend_yield=0.012,  # 1.2 %: the spot model's yield
    spot_price=24500,
)
```

The defaults are also available as `tradesmart.greeks.DEFAULT_RATE` and
`DEFAULT_DIVIDEND_YIELD`.

### Which model, and which underlying

- **Default: Black-76 on the underlying future.** The SDK finds the future in the instrument list
  (the one with the same underlying symbol; when there is none and the option's symbol ends in
  `OPT`, the future whose symbol ends in `FUT` instead, as on BFO, where SENSEX options are listed
  under `BSXOPT` and its futures under `BSXFUT`) and quotes it. It picks the future with the **same
  expiry** as the option; if there is none (typical for weekly options), the **nearest later**
  future, and failing that the **nearest earlier** one. On NFO, BFO, CDS and BCD a future with a
  different expiry stands in for the index/spot forward and is brought to the option's expiry
  with a carry adjustment:

  `forward = F × e^(−(rate − dividend_yield) × (Tf − To))`

  where `F` is the future's price and `Tf`, `To` the years to the future's and the option's
  expiry. The result's `forward` is that adjusted price and `same_expiry_future` is `False`.
  When the expiries match, `same_expiry_future` is `True` and `forward` is `F`.
  **Set `dividend_yield` for these options**, or the forward is off and so are IV and delta
  (a call/put skew on an index; on a weekly currency option a few IV points, or a put with no
  IV at all): for an **index option**, the index's dividend yield (for example `0.013`); for a
  **currency option** (CDS, BCD), the **foreign currency's interest rate** (for example `0.045`
  for USD in USDINR, the Garman–Kohlhagen convention). With the default `0` the carry uses the
  rate alone. Alternatively pass `underlying_price=` with your own forward for the option's
  expiry.
- **MCX: no carry.** An MCX option is an option on the future itself, so `forward` is that
  future's price as quoted, whatever its expiry; `same_expiry_future` still says whether the
  expiries match. `dividend_yield` has no effect.
- **`underlying_price=...`**: you give the future's price (for example from your own stream). The
  SDK selects no future and applies no carry (`dividend_yield` has no effect);
  `same_expiry_future` is `None`.
- **`spot_price=...`**: Black-Scholes-Merton on that spot price, with `dividend_yield`. No future is
  used.
- `option_price=...` overrides the option's last traded price (otherwise fetched with `quote()`),
  for example to test a price you would like to get.
- Passing both `spot_price` and `underlying_price` raises `ValueError`.

### Expiry time and units

Time to expiry runs to the exchange's closing instant on the expiry date, in IST: **NFO and BFO
15:30, CDS and BCD 12:30, MCX 23:30**. Pass `expiry_time=datetime.time(...)` to use another time
of day (and for any exchange not in that list, which otherwise raises `ValueError`). The time must
be naive and is read as IST: a `time` with a `tzinfo` raises `ValueError`.

*Illustrative — an MCX contract that stops trading earlier:*

```python
from datetime import time

g = client.option_greeks("MCX", "YOUR_MCX_OPTION_SYMBOL", expiry_time=time(17, 0))
```

Time is calendar time in years of 365 days. Units of the results:

| Value | Unit |
|---|---|
| `theta` | change in the option price **per calendar day** |
| `vega` | change in price per **1 volatility point** (0.01 of IV) |
| `rho` | change in price per **1 % change in the rate** |
| `iv` | decimal volatility (`0.18` = 18 %) |
| `delta`, `gamma` | per unit move of the underlying price |

The results never contain NaN or infinity: a value that cannot be computed is `None`.

### `status`: what it means and what to do

`status` is always set, and so is `years_to_expiry`. Check it before you use the numbers.

| `status` | Meaning | What to do |
|---|---|---|
| `"ok"` | Normal result. | Use the values. |
| `"near_expiry"` | Under 30 minutes to expiry. The values are valid but unstable: a small price change moves IV and the Greeks a lot. | Use with care; do not size positions from them without judgement. |
| `"expired"` | You called after the exchange close on the expiry day, or later. This is **not an error**: the option has no time value, so `price` is the intrinsic value, `iv` is `None`, `delta` is the at-expiry delta (1 or 0 for a call, 0 or -1 for a put, ±0.5 exactly at the money) and gamma, theta, vega and rho are `0.0`. | Nothing is wrong. Skip expired contracts in your loop, or use the intrinsic value. |
| `"price_at_or_below_intrinsic"` | The option's price is at the intrinsic value (within half a tick) or below it, or no volatility reproduces it, so there is no IV. The second case includes a price **above** what any volatility up to 500 % gives (typically a stale last price on expiry day). `iv` is `None` and the Greeks are the at-expiry values for the option's moneyness (delta as above, the others `0.0`). | Typical for deep in-the-money options and stale prices. Check the quote; pass a fresher `option_price` if you have one. |
| `"no_price"` | The option or the underlying has no last price (illiquid strike, market closed, no trade yet), or, after expiry, the future's quote could not be read for that contract. All values are `None`. | Retry when the market is open, or pass `option_price` / `underlying_price`. |

So there is no exception for "Greeks fail on expiry day": the call returns a result with one of
the statuses above.

After the expiry instant the SDK does not ask TradeSmart for the option's own quote (the
intrinsic value needs only the underlying; TradeSmart still serves quotes for the option and its
future after the close on expiry day). `option_price` in the result is the one you
passed, else `None`. If the future's quote still cannot be read for that contract (`Not_Ok`,
not found, an unreadable reply), the result is `"no_price"` instead of an error; session,
rate-limit, server and network errors are still raised. `"expired"` is what you get from the close on the expiry day until
TradeSmart's next daily script-master refresh (07:00 IST); after that the contract is gone from
the instrument list and `option_greeks()` raises `ValueError` ("option contract not found in
instrument master").

Errors that **are** raised:

- `ValueError` for a symbol that is not in the instrument list, when no underlying future exists,
  for an exchange without a known close time (and no `expiry_time`), for conflicting
  arguments, or for an `option_price` / `underlying_price` / `spot_price` that is not a number
  (`True`, an integer too large for a float); argument errors are raised before any request.
- `ValueError` for a `rate` or `dividend_yield` so extreme (for example `-1e6`) that a discount
  or carry factor such as `exp(-rate * years)` is too large for a float; this is found while
  computing, after the quotes.
- `ResponseParseError` when the cached instrument list is damaged (not UTF-8 or CSV text):
  delete the file and call again.
- `APIError` when TradeSmart answers a `GetQuotes` call with `Not_Ok` (before expiry), plus the usual
  `AuthenticationError`, `RateLimitError` and network errors.

## Live option chain: `stream.option_chain()`

To **watch** an option chain, open it on the stream. Its contracts come from the script master
and its prices, open interest, bid and ask from touchline ticks, so building, reading,
recentring, reconnecting and closing a chain **send no REST request** (the script-master file
download is its only HTTP traffic). `option_chain_snapshot()` (below) is the one-off read.

*Illustrative — the asyncio stream; `NIFTY` is the script master's `Symbol` of the series and
`NSE|26000` a placeholder key for its underlying index:*

```python
from tradesmart import AsyncTradeSmartStream


async def watch():
    async with AsyncTradeSmartStream.from_env() as stream:
        chain = await stream.option_chain(
            "NFO", "NIFTY",
            strike=None,           # centre on the underlying's first price
            count=10,              # listed strikes on each side (1 to 50)
            underlying="NSE|26000",
            auto_recenter=True,    # follow the underlying
            on_update=lambda chain, row: print(row.strike, row.option_type, row.last_price),
        )
        async with chain:  # close() on exit
            ...
            for row in chain.rows():  # sorted by strike, then CE before PE
                print(row.tradingsymbol, row.last_price, row.bid, row.ask, row.open_interest)
            snap = chain.snapshot()  # an OptionChainSnapshot: pcr(), max_pain() as below
            print(snap.pcr(), chain.centre, chain.strikes)
            await chain.recenter(25000)
```

`stream.option_chain(exchange, symbol, *, expiry=None, strike=None, count=25, underlying=None,
auto_recenter=False, on_update=None)`:

- **Series.** `exchange` is one with options in the script master (`NFO`, `BFO`, `MCX`, `CDS`,
  `BCD`). `symbol` is the script master's `Symbol` as filed (`NIFTY`, `BANKNIFTY`; on BFO the
  common name, `SENSEX`, or the code in the file, `BSXOPT`). `expiry` is a `date`; a `datetime` counts as its date (an aware
  one as its IST calendar day). `underlying` is one key, `"NSE|26000"` or `("NSE", "26000")`. `expiry=None` takes the nearest expiry not yet past its close. Bad
  arguments (`count` outside 1 to 50, `auto_recenter` without `underlying`, neither `strike`
  nor `underlying`) raise `ValueError` before anything is downloaded; no matching contract
  raises `ValueError` before anything is subscribed.
- **Window.** The centre is `strike`, or with `strike=None` the underlying's price: its known
  price when you or another chain already hold the underlying (the first window is then in place
  when `option_chain()` returns), else the price of its first acknowledgement or tick (until then
  `rows()` is empty and no contract is subscribed). The window is the `count`
  listed strikes at or below the centre's nearest listed strike and the `count` above it, each
  with CE and PE: **4 × `count` contracts, at most 200**, plus the underlying key. Strikes are
  counted in listed steps, and the window is shorter at the edge of the listed range.
- **Rows.** `rows()` returns `ChainRow`s with `last_price`, `open_interest`, `volume`, `close`,
  `bid`, `ask`, `previous_open_interest` and `updated_at` (when the last touchline
  message, acknowledgement or tick, for that contract arrived while the chain held it; `None`
  until the first), taken from the stream's latest merged values: a row starts with the subscription
  acknowledgement's values and changes with every tick. `snapshot()` returns an
  `OptionChainSnapshot` of the current values (contracts with no value yet are in `missing`), so
  PCR and max pain work as for `option_chain_snapshot()`. `centre`, `strikes`, `expiry`,
  `exchange` and `symbol` are read-only; a closed chain still reads its last values.
- **Recentre.** `recenter(strike)` subscribes the new contracts first and releases the dropped
  ones after; contracts in both windows keep their values. It first re-reads the script master,
  so strikes listed since the chain was opened are used. With `auto_recenter=True` the chain
  recentres on its own when the strike nearest the underlying's price is **2 listed strikes or
  more** from the centre, **at most once every 5 seconds**. Automatic recentres never download
  the script master; they use the list read last.
- **Updates.** On the asyncio stream `on_update(chain, row)` runs in the receive path: a plain
  function inline (keep it short), an `async def` one as a task. Its exceptions are logged on the
  `tradesmart` logger. On `TradeSmartStream` (callbacks) `stream.option_chain(...)` takes the same
  arguments and blocks until the chain is open (start the stream first; before `start()` it
  raises `TradeSmartError`); `on_update` must be a plain function, runs on the callback thread
  after your own `on_touchline` for the same tick, and its exceptions go to `on_error`. The
  sync chain has the same methods without `await`, and `with chain:` closes it. The sync
  stream's `option_chain(...)` and the chain's `recenter()` and `close()` wait for the stream
  thread and raise `RequestTimeoutError` when it does not finish in time; so can leaving a
  `with chain:` block. After a `close()` timeout the chain's keys are normally still released in
  the background; check `chain.closed`, and call `close()` again if it is still `False`.
- **Subscriptions.** A chain shares the stream's connection and its 1,000-subscription limit
  with your own subscriptions; see [Live option chains on the stream](streaming.md#live-option-chains-on-the-stream)
  for how the keys are shared. Opening a chain or calling `recenter()` beyond the limit raises
  `SubscriptionLimitError` and changes nothing. When the first window of a `strike=None` chain
  or an automatic recentre would go beyond it, nothing is raised into the stream: the chain keeps
  its old window and the error goes to `on_error` (callbacks stream) or is logged as a WARNING
  (asyncio stream); the next try waits 5 seconds.
- **Close.** `close()` (or leaving `with` / `async with`) releases every key the chain holds and
  stops its callbacks. Closing or stopping the stream closes its chains.
- **Known limitation.** A `strike=None` chain whose underlying key you (or another chain) already
  hold, but whose subscription TradeSmart has not acknowledged yet, can centre on an older cached
  price of that key. The next automatic recentre (with `auto_recenter=True`) corrects it, or call
  `recenter()`.

A runnable example that needs no account is `examples/live_option_chain.py` (it runs on the
offline broker).

### Live Greeks, buildup, PCR and max pain from the stream

A live chain keeps its rows, PCR and max pain current; Greeks and buildup you compute yourself
from its rows. Nothing here sends a REST request.

- **PCR and max pain.** `chain.snapshot()` is an `OptionChainSnapshot`, so `pcr()` (by open
  interest, or `pcr(by="volume")`) and `max_pain()` work on it. They cover **the chain's window
  only** (4 × `count` contracts), not every strike of the series: open the chain with a `count`
  wide enough for the reading you want.
- **Buildup.** Each row has `last_price`, `close`, `open_interest` and `previous_open_interest`,
  so `tradesmart.analytics.classify_buildup(last_price - close, open_interest -
  previous_open_interest)` gives the same previous-day reading as `buildup_from_snapshot()`
  ([Buildup](#buildup-buildup)); a missing value is `NEUTRAL`.

**Greeks** come from `tradesmart.greeks.greeks_from_price()` with the row's price and the
stream's price of the underlying future. `option_greeks()` makes these choices for you on each
call; here they are yours:

- **Underlying.** Black-76 needs the **future with the chain's expiry** (for a weekly series
  without one, bring a later future to the chain's expiry with the carry formula in
  [Which model](#which-model-and-which-underlying)). Subscribe it on the stream; the index or
  spot price is not the forward.
- **Expiry instant.** The exchange's close on the expiry date in IST (NFO and BFO 15:30, CDS and
  BCD 12:30, MCX 23:30; [Expiry time and units](#expiry-time-and-units)), not midnight.
- **Option price.** The last price can be old in a quiet strike; the mid of bid and ask (when both
  are known) is often the better input. Pass `tick_size=` (the script master's `TickSize`) so a
  price within half a tick of intrinsic gives `price_at_or_below_intrinsic`.
- **Rate.** `0.065` below; use your own (the defaults are in
  [Risk-free rate](#risk-free-rate-and-dividend-yield-the-defaults-and-how-to-change-them)).
- **Statuses.** Check `status` as for `option_greeks()`: `no_price` and
  `price_at_or_below_intrinsic` (no IV) are normal for deep in-the-money or stale strikes.
- **Cost.** Each call solves for the IV. A chain of `count=25` is 100 contracts and a busy one ticks
  many times a second, so recompute on a timer (below) rather than in `on_update` for every tick.

*Illustrative — the asyncio stream; `NFO|YOUR_FUTURE_TOKEN` stands for the future of the chain's
expiry (its token from the script master), `NSE|26000` for the index:*

```python
import asyncio
from datetime import datetime, time

from tradesmart import AsyncTradeSmartStream
from tradesmart.analytics import classify_buildup
from tradesmart.greeks import greeks_from_price
from tradesmart.models.base import IST

FUTURE = "NFO|YOUR_FUTURE_TOKEN"  # the future with the chain's expiry
RATE = 0.065                      # your rate
TICK_SIZE = 0.05                  # the options' TickSize from the script master


def option_price(row):
    """Mid of bid and ask when both are known, else the last price (None when neither)."""
    if row.bid and row.ask:
        return (row.bid + row.ask) / 2
    return row.last_price


def change(now, before):
    """now - before, or None when either is unknown (classify_buildup then says NEUTRAL)."""
    return None if now is None or before is None else now - before


async def live_greeks():
    async with AsyncTradeSmartStream.from_env() as stream:
        await stream.subscribe_touchline([FUTURE])
        chain = await stream.option_chain("NFO", "NIFTY", count=10, underlying="NSE|26000")
        close = datetime.combine(chain.expiry, time(15, 30), tzinfo=IST)  # NFO close
        async with chain:
            while True:
                tick = stream.snapshot(FUTURE)  # wire-keyed dict, None until the first tick
                future = tick.get("lp") if tick else None
                years = (close - datetime.now(IST)).total_seconds() / (365 * 24 * 3600)
                for row in chain.rows():
                    g = greeks_from_price(
                        option_price(row),
                        float(future) if future is not None else None,  # None -> "no_price"
                        row.strike,
                        years,
                        RATE,
                        row.option_type,
                        tick_size=TICK_SIZE,
                    )
                    buildup = classify_buildup(
                        change(row.last_price, row.close),
                        change(row.open_interest, row.previous_open_interest),
                    )
                    print(row.strike, row.option_type, g.status, g.iv, g.delta, buildup.value)
                snap = chain.snapshot()  # PCR and max pain of the chain's window
                pain = snap.max_pain()
                print("PCR", snap.pcr(), "max pain", pain.strike if pain else None)
                await asyncio.sleep(1)  # recompute once a second, not on every tick
```

The same works on `TradeSmartStream` (callbacks), with `with chain:` and `time.sleep(1)` on your
own thread. To react to a tick instead, read the row in `on_update(chain, row)` and recompute
only that row, at most every so often per contract. A row's numbers are `Decimal`; the function
takes `Decimal`, `int` or `float`.

## Option chain snapshot: `option_chain_snapshot()`

*Illustrative — symbol and strike are placeholders:*

```python
snap = client.option_chain_snapshot("NFO", "YOUR_NFO_SYMBOL", strike_price=24000, count=10)

for row in snap.rows:  # sorted by strike, then CE before PE
    print(row.strike, row.option_type, row.tradingsymbol, row.last_price, row.open_interest)

print("PCR (open interest):", snap.pcr())  # or snap.pcr(by="volume")
pain = snap.max_pain()  # None when no open interest is known
if pain is not None:
    print("Max pain strike:", pain.strike)
if snap.missing:
    print("No usable quote for:", ", ".join(snap.missing))
```

It calls `option_chain()` (`count` strikes either side of `strike_price`, CE and PE) and then
`quote()` for every contract. **That is 1 + 4 × `count` requests**: one `GetOptionChain` and up
to 4 × `count` `GetQuotes` (**101 requests at the default `count=25`**). `GetOptionChain` is
limited to 5 calls a second and 60 a minute, quotes to 100 a second and 1,000 a minute, and
`count` must be 1 to 50 (`RequestValidationError` otherwise, nothing sent). It is a one-off read:
keep `count` small and never poll it in a loop; to watch a chain use the
[live option chain](#live-option-chain-streamoption_chain). The sync client quotes one contract after
another; the async client keeps at most 10 in flight and cancels the pending ones if a fatal
error occurs.

- `snapshot.rows` has one `ChainRow` per contract (`strike`, `option_type`, `tradingsymbol`,
  `token`, `last_price`, `open_interest`, `volume`, `close`), all prices as `Decimal`. The
  live-chain fields `bid`, `ask`, `previous_open_interest` and `updated_at` are `None` here.
- `snapshot.missing` lists the contracts that have **no usable quote**: the quote for that
  contract alone failed (`Not_Ok`, not found) or was unreadable, or the contract itself is
  unusable (no token, no strike, or a type other than CE or PE). Each entry is the trading symbol, else the token, else
  `"<strike> <type>"`. The analytics are computed on the rest.
- Errors that are not about one contract are raised, not hidden in `missing`: an expired session
  (`AuthenticationError`), `RateLimitError`, `ServerError`, `ConfigurationError`,
  `RequestValidationError`, network errors (`NetworkError`, `RequestTimeoutError`) and any other
  unexpected error. Only a plain `APIError` (`Not_Ok` for that contract), `NotFoundError` and
  `ResponseParseError` are treated as that one contract's failure. A failure of the chain lookup
  itself is raised too.

### Put-call ratio

`snapshot.pcr(by="oi")` is the total put quantity divided by the total call quantity, by open
interest (`"oi"`, the default) or by traded volume (`"volume"`). It is `None` when the call total
is zero. It covers **only the contracts in the snapshot**, that is the window of strikes you asked
for, not the whole chain; a different `count` gives a different PCR. The same function is
`tradesmart.analytics.pcr(snapshot, by=...)`.

### Max pain

`snapshot.max_pain()` returns the strike (candidate strikes are those in the snapshot) at which
the total payout to option buyers would be lowest, with the payout at each candidate in
`.payouts`; ties go to the lowest strike. It returns a `MaxPain` (fields `strike` and `payouts`)
or `None`; `None` only when every open-interest value is missing. If all open interest is zero
(for example before the market opens) every strike ties and the lowest strike is returned: that
result is meaningless, so check that open interest is non-zero first.
**Outside the window it is approximate:** open interest on strikes you did not fetch is not
counted, so widen `count` until the result stops changing before you rely on it. Also available
as `tradesmart.analytics.max_pain(snapshot)`.

### Greeks for a whole chain

`option_greeks()` reads the instrument list and quotes the option and its future on every call, so
for many contracts compute in bulk: take one snapshot, quote the future once, and call
`tradesmart.greeks.greeks_from_price()` for each row. It needs the underlying price, the strike,
the time to expiry in years (calendar time, 365-day years, to the exchange's closing instant) and
the rate; `status` works as described above. Every number may be a `float`, an `int` or a
`Decimal` (the SDK's prices are `Decimal`); the `float()` calls below are optional.

*Illustrative — symbols, tokens and the expiry date are placeholders:*

```python
from datetime import date, datetime, time

from tradesmart import TradeSmart
from tradesmart.greeks import greeks_from_price
from tradesmart.models.base import IST

EXPIRY = date(2026, 11, 26)  # the chain's expiry date
CLOSE = datetime.combine(EXPIRY, time(15, 30), tzinfo=IST)  # NFO close; see the table above

with TradeSmart.from_env() as client:
    snap = client.option_chain_snapshot("NFO", "YOUR_NFO_SYMBOL", strike_price=24000, count=10)
    future = client.quote("NFO", "YOUR_FUTURE_TOKEN").last_price  # one quote for the whole chain
    years = (CLOSE - datetime.now(IST)).total_seconds() / (365 * 24 * 3600)
    for row in snap.rows:
        if row.last_price is None or future is None:
            continue
        g = greeks_from_price(
            float(row.last_price),
            float(future),  # Black-76 on the future (same expiry as the chain)
            float(row.strike),
            years,
            0.065,  # your rate
            row.option_type,
        )
        print(row.strike, row.option_type, g.status, g.iv, g.delta)
```

Use a future with the same expiry as the chain, or adjust it yourself with the formula above
(`future × math.exp(-(rate - dividend_yield) * (future_years - years))`): `option_greeks()` does
the carry adjustment for you only for the single option it is asked about (and never on MCX,
where the option is on the future itself).

## Buildup: `buildup()`

*Illustrative — `"12345"` stands for a futures or option token from the script master or
`search_instruments()`:*

```python
reading = client.buildup("NFO", "12345")
print(reading.state, reading.price_change, reading.oi_change, reading.basis)
```

`reading.state` is a `tradesmart.Buildup`:

| State | Price | Open interest |
|---|---|---|
| `LONG_BUILDUP` | up | up |
| `SHORT_BUILDUP` | down | up |
| `LONG_UNWINDING` | down | down |
| `SHORT_COVERING` (also called short unwinding) | up | down |
| `NEUTRAL` | unchanged, or a change is missing (or not a finite number) | |

**Two sources, two baselines** (the reading's `basis` says which one was used):

- **From the stream (recommended).** `tradesmart.analytics.buildup_from_snapshot(...)` compares
  today's last price with the **previous close** and today's open interest with the **previous
  day's open interest** (`poi`). Both sides use the previous-day baseline, so the reading is
  consistent. Use it when you already run a stream, and for anything chain-wide.
- **REST `buildup()`.** The price change is the last price minus the **previous close**, but
  TradeSmart's REST API has no previous-day open interest, so the open-interest change is the
  sum of today's candle changes: **since today's open** (`basis="since_open"`). The two sides use
  different baselines, so it can disagree with the stream reading, for example after an
  overnight gap that moved the price but where the day's OI change is small or opposite.

*Illustrative — subscribe, then classify from the latest merged values (`stream.snapshot(key)` is
`None` until the first tick arrives):*

```python
from tradesmart import TradeSmartStream
from tradesmart.analytics import buildup_from_snapshot

with TradeSmartStream.from_env() as stream:
    stream.subscribe_touchline(["NFO|12345"])
    # ... wait for ticks, then:
    tick = stream.snapshot("NFO|12345")
    if tick is not None:
        print(buildup_from_snapshot(tick).state)
```

Buildup for a whole chain needs one stream subscription per contract (a REST loop would need
several calls per contract and would hit the rate limits), then
`buildup_from_snapshot()` on each contract's latest values. A [live option chain](#live-option-chain-streamoption_chain)
holds those subscriptions for a whole series, and its rows carry `open_interest` and
`previous_open_interest`.

## Related

- [Market data](market-data.md): quotes, candles and the plain `option_chain()`.
- [Streaming](streaming.md): subscriptions, snapshots and how live chains share the stream.
- [Troubleshooting](troubleshooting.md): error messages.
