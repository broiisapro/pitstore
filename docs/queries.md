# Queries

A query opens one snapshot at one moment, `asof`, and sees only the rows with
`known_at <= asof`. A row known exactly at `asof` counts.

```python
from pitstore.query import SnapshotView

view = SnapshotView(storage, snapshot_id, asof)
view.latest(["SYN000017"], ["close", "book_equity"])
view.actions(["SYN000017"])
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

## Splits and dividends

`actions` gives every split and dividend that was known and not called off, including announced
ones whose ex-date is still to come. The newest known version of each counts. Prices are never
changed here.

## How it works

DuckDB reads the Parquet files through PyArrow and numbers the known rows of each entity and
field, newest first; the answer is number one. The queries are at the top of
`pitstore/query/view.py`. DuckDB returns rows in any order, so results are sorted afterwards.

`pitstore.testing.MemoryView` answers the same questions with plain loops. The tests compare
both on 500 random sets of rows and moments, and fail if ties, corrections, withdrawals or
late news didn't come up.
