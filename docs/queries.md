# Queries

A query opens one snapshot at one moment, `asof`, and sees only the rows with
`known_at <= asof`. A row known exactly at `asof` counts.

```python
from pitstore.query import SnapshotView

view = SnapshotView(storage, snapshot_id, asof)
view.latest(["SYN000017"], ["close", "book_equity"])
view.history(["SYN000017"], ["close"], date(2018, 1, 1), date(2018, 6, 29))
view.actions(["SYN000017"])
view.members("synth_all")
```

`asof` is a datetime with a time zone; one without is refused. `storage` is anything with
`dataset(snapshot, dataset, group)`, which returns the rows of one group as a PyArrow dataset.

## The newest value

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

`lookback=30` turns a value into null when its `valid_from` is more than 30 days before the
day of `asof` in New York. An entity without any known row is left out.

## History

`history` gives the series as it looked at `asof`: one row per `valid_from` from `start` to
`end`, both included. For each `valid_from` it takes the latest known `known_at`, then the
highest `ingest_id`. A correction that came later isn't in it, so the same series asked at two
moments differs only where something was restated in between. A withdrawn value is a null row.

## Universe members

`members` gives everyone known to belong on the day of `asof` in New York. For each entity and
`valid_from` the newest known row counts. Its first day has to have come, and its last day,
`valid_to`, isn't included.

- An entity that leaves later is there until the day it leaves, so nothing that was delisted
  is missing from the past.
- A leaving that nobody knew about yet doesn't count yet, even if it had already happened.
- An entity that comes back has a second row with a later `valid_from`.

## Splits and dividends

`actions` gives every split and dividend that was known and not called off, including announced
ones whose ex-date is still to come. The newest known version of each counts. Prices are never
changed here.

## How it works

PyArrow reads only the entities and fields that were asked for. DuckDB drops what wasn't known
yet and numbers the rest, newest first; the answer is number one. For `latest` it numbers the
rows of each entity and field, for the others those of each `valid_from` as well. The queries
are at the top of `pitstore/query/view.py`. DuckDB returns rows in any order, so results are
sorted afterwards.

`pitstore.testing.MemoryView` answers the same questions with plain loops. For each
kind of question the tests compare both on 500 random sets of rows and moments, and fail if
ties, corrections, withdrawals or late news didn't come up.
