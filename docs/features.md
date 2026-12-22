# Sessions, adjusted prices and features

How prices become comparable over time. The ten features built on them are planned.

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
