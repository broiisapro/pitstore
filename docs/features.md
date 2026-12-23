# Sessions, adjusted prices and features

How prices become comparable over time, and the ten features that come with the package.

## Trading sessions

A return over 21 sessions isn't one over 21 days or 21 rows: exchanges have holidays, and a price can be missing. `pitstore.calendars` counts sessions.

```python
from datetime import date
from pitstore.calendars import trading_calendar

new_york = trading_calendar("XNYS")  # or "XTSE", Toronto
new_york.on_or_before(date(2018, 7, 4))  # 2018-07-03, since the 4th is a holiday
new_york.back(date(2018, 7, 5), 4)  # 2018-06-28, four sessions earlier
new_york.between(date(2018, 7, 2), date(2018, 7, 5))  # the 2nd, 3rd and 5th
new_york.hours(date(2018, 7, 3))  # 13:30 to 17:00 UTC, a half day
```

New York is covered from 1960 to 2035 and Toronto from 1990 to 2035. Any other day is a `CalendarError`. Sessions in the future follow today's holiday rules, so a closure that hasn't been announced yet isn't in them.

## Adjusted prices

`pitstore.corpactions` adjusts raw closes when they're read, with the splits and dividends known at the moment of the view. [Architecture](architecture.md#adjusted-prices) has the formula and an example with numbers.

| Function | Gives |
|---|---|
| `adjusted_closes(view, entities, start, end)` | `close` and `close_adj` of every session in the range |
| `total_return_index(view, entities, start, end)` | `tr_index`: what 1 invested at the first session's close became, with dividends reinvested |

What to expect from them:

- An entity's rows stop at its newest known close, even if the range goes on. At that session `close_adj` equals `close`.
- `close_adj` of the same session changes with the moment you ask at. It doesn't change with the range.
- A session without a price is a row with nulls. The older price isn't carried forward.
- If the close before a dividend is missing, its factor is unknown, and so is every adjusted price before it. The same goes for a dividend as large as the close, or a split ratio that isn't positive.
- `tr_index` is null for the whole range if there's no adjusted price on its first session. Start at a session on which the entity traded.

Both count New York's sessions unless told `exchange="XTSE"`, because a stored row doesn't say where its entity is traded.

## The ten features

Here `s0` is the session of the entity's newest known close, and `close_adj(s)` is the adjusted price of session `s`. "n sessions back" counts on the exchange's calendar.

| Feature | Definition | Reads | As a series |
|---|---|---|---|
| `close_adj` | Adjusted price at `s0`, which equals the raw close there | `close`, `split`, `dividend` | yes |
| `ret_1d` | `close_adj(s0) / close_adj(1 back) − 1` | `close`, `split`, `dividend` | yes |
| `ret_21d` | `close_adj(s0) / close_adj(21 back) − 1` | `close`, `split`, `dividend` | yes |
| `ret_252d_skip21` | `close_adj(21 back) / close_adj(252 back) − 1`: a year's return without its last month | `close`, `split`, `dividend` | yes |
| `vol_63d` | Sample standard deviation of the last 63 daily returns, times √252 | `close`, `split`, `dividend` | yes |
| `dollar_volume_21d` | Mean of raw close × raw volume over the last 21 sessions | `close`, `volume` | yes |
| `mkt_cap` | Newest share count × the ratio of every split after its date, up to `s0` × raw close at `s0` | `shares_outstanding`, `close`, `split` | no |
| `book_to_market` | Newest `book_equity` / `mkt_cap` | `book_equity`, `shares_outstanding`, `close`, `split` | no |
| `earnings_yield` | Newest `net_income_fy` / `mkt_cap` | `net_income_fy`, `shares_outstanding`, `close`, `split` | no |
| `fx_usdcad` | Newest known rate, Canadian dollars per US dollar, the same for every entity | `fx_usdcad` | yes |

A feature may read only what's listed for it. Anything else is an error.

```python
from pitstore.features import evaluate, evaluate_history

evaluate(["ret_21d", "mkt_cap"], view, ["SYN000001", "SYN000002"])  # one row per entity
evaluate_history("ret_21d", view, "SYN000001", start, end)  # one row per session
```

Ask for several features in one call if you need them. What they have in common is read from the store once and prices are adjusted once. The values are the same, to the last bit, as from one call for each.

### When a value is null

- A price is missing on a session the feature needs. For `vol_63d` that's any of 64 sessions, and for `dollar_volume_21d` any of 21. An older price is never used in its place.
- The entity hasn't traded for long enough, or nothing is known of it.
- The newest value was withdrawn.
- `mkt_cap` would be zero or negative. Then so are both ratios. A negative book equity or a loss is fine and gives a negative ratio.

### Series

A series shows each session as it looks from the one moment of the view. A price corrected last week is corrected in the whole series. It stops at the newest known close; `fx_usdcad` stops at the day of the question and carries the newest rate over days without one. `tr_index` can only be asked for as a series.

`mkt_cap`, `book_to_market` and `earnings_yield` have none and raise `NoHistory`. Results for December are filed in February, so a series seen from March would put them next to January's prices, before anyone had them. For a backtest, ask `evaluate` once for each date. That's right for every feature, not only for these three.

## Known limits

- **All sessions are New York's.** The features have no way to tell that an entity is traded in Toronto.
- **A share count is taken to be in the shares of its own date.** If a company files an old count already multiplied by a later split, that split is counted twice.
- **A spin-off recorded as a split makes `mkt_cap` wrong.** Some price sources give a spin-off a split factor. That's right for adjusted prices, but no new shares were made, so multiplying an older share count by it gives a wrong value until the next report.
