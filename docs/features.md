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

### Features that use features

An input is a stored field or another feature. `book_to_market` and `earnings_yield` are made from `mkt_cap`, which is worked out once if several features need it. A feature can only use ones that were defined before it, so they can't go round in a circle. `pitstore.features.graph.in_order()` gives an order in which each feature comes after what it uses. It's always the same one.

```python
from pitstore.features.formulas import formula


@formula("book_to_market", ("mkt_cap", "book_equity"))
def book_to_market(panel): ...
```

### Code hash

`pitstore.features.code.code_hash(name)` is a SHA-256 of all the code that can change a feature's value. It decides whether a stored value may still be used. It starts at the feature's function and follows every name into `pitstore/features/`, `corpactions/` and `calendars.py`, so a change to a helper changes the hash of the features that use it and of no other. Comments, docstrings and layout don't count.

This works by reading the code, and code that hides its names is refused: `getattr`, `import *`, or a statement at the top level of a module that isn't an import, function, class or constant. A test also runs every feature and checks that no function ran which its hash leaves out.

It doesn't cover the rest of pitstore, Polars, NumPy or `exchange_calendars`. The key of a [stored value](#stored-features) does.

### Stored features

`materialize` works features out for every entity in a snapshot and keeps the values in the store. `evaluate_stored` gives the same answer as `evaluate`, to the last bit, but reads what's stored and calculates only the rest. `PitStore.features`, `pitstore query` and the web API do the same by themselves. `repro` and `lineage` always calculate.

```python
from datetime import UTC, datetime

from pitstore.features.materialize import evaluate_stored, materialize
from pitstore.query import SnapshotView
from pitstore.storage import open_storage

store = open_storage("demo")
moments = ["2018-06-29T22:00:00Z", "2018-07-31T22:00:00Z"]
print(materialize(store, ["ret_21d", "mkt_cap"], moments))

view = SnapshotView(store, store.resolve(None), datetime(2018, 6, 29, 22, tzinfo=UTC))
evaluate_stored(store, ["ret_21d", "mkt_cap"], view, ["SYN000001", "SYN000002"])
```

A stored value is used only if all of this is the same: the snapshot, the moment to the microsecond, the feature's code hash, the code that reads the store (`pitstore/query/`, `registry.py`, `storage/` and the modules they import, without `lineage.py`), the versions of DuckDB, PyArrow, Polars, NumPy, `exchange_calendars` and pitstore, and the kind of machine. Otherwise it's calculated again. Old files are never used by mistake, but they stay in `derived/` until you delete them, which is safe while nobody uses the store.

- Asking with a `lookback` never uses stored values, because the answer is different.
- A feature's value for one entity must not depend on which other entities were asked for. That's true for all ten. A rank among the entities asked for can't be stored.
- Restart Python after changing code. The hash reads the files, and a running program may still hold the old code.

## Known limits

- **All sessions are New York's.** The features have no way to tell that an entity is traded in Toronto.
- **A share count is taken to be in the shares of its own date.** If a company files an old count already multiplied by a later split, that split is counted twice.
- **A spin-off recorded as a split makes `mkt_cap` wrong.** Some price sources give a spin-off a split factor. That's right for adjusted prices, but no new shares were made, so multiplying an older share count by it gives a wrong value until the next report.
