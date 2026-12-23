# Queries

A question names a snapshot and a moment, `asof`, and sees only the rows with
`known_at <= asof`. A row known exactly at `asof` counts.

```python
from pitstore.store import PitStore

pit = PitStore("my-store")
pit.features(
    universe="synth_all",
    fields=["close_adj", "ret_21d", "book_to_market"],
    asof="2018-06-29T22:00:00Z",
)
pit.history("SYN000017", "close_adj", "2018-01-02", "2018-06-29", asof="2018-06-29T22:00:00Z")
```

- `asof` is text or a datetime, with a time zone. One without is refused.
- `snapshot` is an id or its first 8 or more characters. Left out, it's the newest build.
  `pit.resolve(snapshot)` gives the full id. Keep it with a result to get the same one later.
- Unknown fields, universes and snapshots are errors, not empty answers.
- A store on S3 opens as `PitStore("s3://bucket/prefix", config="configs/s3.yaml")` and gives the
  same answers. [Storage](storage.md#on-s3) has the settings.

## A cross-section

`features` gives `entity_id` and one column per field, one row per entity, sorted. Name a
`universe`, for its members at `asof`, or `entities`. The fields can be stored ones and
[features](features.md) in any mix. `fx_usdcad` is both, and here it's the feature: the same
rate for every entity.

What isn't known is null, also for an entity the store has never seen.

With `lookback=30`, a newest value counts as unknown when its `valid_from` is more than 30 days
before the day of `asof` in New York. That goes for what a feature reads as well: `ret_21d` is
null if the newest close is too old, and `mkt_cap` also if the share count is. An income
starts on the first day of its year, so a short `lookback` always removes `net_income_fy` and
`earnings_yield`.

## A series

`pit.history` gives `entity_id`, `day` and `value` from `start` to `end`, both included, as it
all looked at `asof`. For a feature, or `tr_index`, `day` is a trading session. For a stored
field it's the `valid_from`.

## The view

`pit.view(asof)` gives everything else that was known at the moment. Features are computed from
nothing but this view.

```python
view = pit.view("2018-06-29T22:00:00Z")
view.latest(["SYN000017"], ["close", "book_equity"])
view.history(["SYN000017"], ["close"], date(2018, 1, 1), date(2018, 6, 29))
view.actions(["SYN000017"])
view.members("synth_all")
```

### The newest value

`latest` gives one row per entity and field. Among the known rows it takes the latest
`valid_from`, then the latest `known_at`, then the highest `ingest_id`.

| `valid_from` | `known_at` | `value` | |
|---|---|---|---|
| 1 Jan | 1 May | 100 | first report |
| 1 Apr | 1 Aug | 110 | next period |
| 1 Jan | 1 Sep | 80 | correction of the first period |
| 1 Apr | 1 Oct | null | the second period is withdrawn |

- In June the answer is 100.
- In August it's 110. It's still 110 in September, because the correction is about an older period.
- From October it's null. A withdrawn value never falls back to an older one.

Here `lookback=30` keeps the row of a value that's too old, with null as its value. An entity without any known row is left out.

### History

`history` gives the series as it looked at `asof`: one row per `valid_from` from `start` to
`end`, both included. For each `valid_from` it takes the latest known `known_at`, then the
highest `ingest_id`. A correction that came later isn't in it, so the same series asked at two
moments differs only where something was restated in between. A withdrawn value is a null row.

### Universe members

`members` gives everyone known to belong on the day of `asof` in New York. For each entity and
`valid_from` the newest known row counts. Its first day has to have come, and its last day,
`valid_to`, isn't included.

- An entity that leaves later is there until the day it leaves, so nothing that was delisted
  is missing from the past.
- A leaving that nobody knew about yet doesn't count yet, even if it had already happened.
- An entity that comes back has a second row with a later `valid_from`.

### Splits and dividends

`actions` gives every split and dividend that was known and not called off, including announced
ones whose ex-date is still to come. The newest known version of each counts. Prices are never
changed here.

## Lineage

`lineage` says what an answer depended on: the snapshot, the features with the stored fields
they may read, and the ingests with their settings and raw files.

```python
from pitstore.query.lineage import lineage
from pitstore.repro import Query
from pitstore.storage import open_storage

found = lineage(open_storage("my-store"), None, Query.load("query.yaml"))
print("\n".join(found.lines()))
```

It answers the question again and notes where the rows came from. An ingest is listed if it
holds a row that decided something the calculation read:

- The newest known version counts. A version that was corrected later doesn't, and neither does
  a row that nobody knew yet.
- A row that takes something back counts: a withdrawn value, a split that was called off, a
  company that left the universe. Without it the answer would be different.
- With a `lookback`, a newest value that's too old doesn't count.

Without all the other ingests the answer would be the same, and the tests check exactly that on
random rows. The opposite isn't promised: a feature may get a row and not need it, such as a
split that's announced but still to come.

Raw files are listed per ingest. If one ingest fetched reports of a hundred companies, all its
files are there, also when the question was about one of them.

## How it works

PyArrow reads only the entities, fields and days that were asked for. DuckDB drops what wasn't
known yet and numbers the rest, newest first; the answer is number one. For `latest` it numbers
the rows of each entity and field, for the others those of each `valid_from` as well. The
queries are at the top of `pitstore/query/view.py`. DuckDB returns rows in any order, so results
are sorted afterwards.

Four things save time and never change an answer:

- `latest` first reads rows whose `valid_from` is at most 370 days old. If one of them is known,
  an older row can't be the newest. Only entities and fields without one are looked up in the
  rest of the history.
- A `PitStore` keeps the files of a snapshot open, because they never change. A new build is
  still noticed. If you change a file by hand, open the store again, and run `verify`.
- Within one `features` call the prices are read and adjusted once for all features.
- `features` reads values that were [stored before](features.md#stored-features) and calculates
  only the rest. A `lookback` and a series are always calculated.

`pitstore.testing.MemoryView` answers the same questions with plain loops. For each
kind of question the tests compare both on 500 random sets of rows and moments, and fail if
ties, corrections, withdrawals or late news didn't come up.

The number of threads doesn't change an answer: the tests compare one with eight, to the last
bit. `PitStore(root, threads=1)` limits DuckDB if other work needs the cores.

## Speed

| Question | First, ms | Median, ms | Worst, ms | Target |
|---|---|---|---|---|
| 10 features of 500 entities at one moment | 311 | 165 | 186 | below 300: met |
| 8 stored fields of 500 entities at one moment | 77 | 84 | 114 | none |
| `close_adj` of one entity, 5031 days | 61 | 55 | 163 | below 100: met |
| `close` of one entity, 5031 days | 24 | 23 | 26 | none |

```
uv run pitstore ingest synthetic --root speed --seed 7 --entities 550 --years 20
uv run pitstore build --root speed
uv run pitstore bench --root speed
```

Measured on 22 December 2026 on an Apple M5 with 10 cores and 32 GB, macOS 27.3, Python 3.12.13.
The load was 8.4 before the run and 9.2 after it. Of the two runs with a load below 10 before and
after, this is the slower one; the other had medians of 126 and 44 ms for the two targets. On a busy
machine they can be missed: while other programs raised the load from 10 to 23, the medians were
373 and 189 ms.

The first time a question is asked, the files have to be opened, so it's listed apart. If the
store has [stored features](features.md#stored-features), the first question about features also
reads the code of pitstore, once per program, for their key. When this table was measured, it did
that on every store. Median and worst are of the 20 runs after the first, and the target is for the
median. 5031 days are the trading days of 20 years. The store has 5.6 million rows in 23 MB. If
features are stored at the last session of 2019, `bench` reads those.

### With 1,000 companies over 25 years

| Question | Calculated, ms | Worst | Stored, ms | Worst |
|---|---|---|---|---|
| 10 features of 950 entities at one moment | 390 | 541 | 29 | 38 |
| `ret_252d_skip21` of 950 entities at one moment | 242 | 436 | 10 | 18 |
| 3 features of 950 entities at each of 12 month ends | 3454 | 4232 | 120 | 139 |
| `close_adj` of one entity, 6294 days | 53 | 94 | not stored | |

```
uv run python -m pitstore.bench --scale
```

This makes a store of synthetic data in a temporary folder, asks the questions and deletes the
store, also if something fails. 50 of the 1,000 companies are delisted before the last day, which
leaves 950. The three features of the third question are `ret_252d_skip21`, `vol_63d` and
`book_to_market`, all through 2019: what a study needs to rank companies once a month.

"Stored" means that the values were [stored before](features.md#stored-features), so they only
have to be read. The test stops if a stored answer isn't equal to the calculated one. Storing 43
features, 10 at the last moment and 3 at each of the 11 other month ends, took 9.4 seconds once.
Series are always calculated.

| | Measured | Limit |
|---|---|---|
| Rows | 12.7 million, 6.2 million of them closes | none |
| Size of the store, with 0.5 MB of stored features | 53 MB | 2 GB: met |
| Most memory used by the whole run | 5.93 to 8.03 GB | 8 GB: **missed** in 3 of 11 runs |
| Making the rows, and writing them | 1.6 s and 6.8 s | none |

The same machine and day as above, with other programs keeping it busy (a load of about 40).
Times are the median and worst of the 10 runs after the first. Of two runs this is the slower
one; in the other the medians of the first three questions were 266, 148 and 1338 ms calculated,
and 16, 7 and 68 ms stored.

The memory is from 11 runs, because it differs from run to run: 5.93 and 6.05 GB in the two runs
above, 7.67 GB in one later on, and 7.21 to 8.03 GB in eight runs on 23 December 2026 at a load of
6 to 17. Three of those eight went over the limit, by 0.03 GB at most. Most of it goes into making
and writing the rows: `pitstore ingest synthetic` alone, with as many rows, needed 6.47 to 6.69 GB
in three runs, and `pitstore bench` on that store less than 1 GB.
