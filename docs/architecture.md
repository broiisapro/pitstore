# Architecture

pitstore answers one kind of question: what did we know at a given moment? Everything here follows from keeping that answer right, and from being able to give the same answer again later.

## Two clocks

Every value in the store has the same shape, whether it's a price, a split, a company's income or the membership of a universe:

| Column | Meaning |
|---|---|
| `entity_id` | Who it's about: a ticker in capitals, or `USDCAD` |
| `field` | What it is, such as `close` or `net_income_fy` |
| `value` | The number. Null means it was withdrawn |
| `valid_from`, `valid_to` | The period it describes. The end isn't included, and may be open |
| `known_at` | When it could first be known, in UTC |
| `source`, `ingest_id` | Where it came from |

`valid_from` is the first clock and `known_at` is the second. A year's net income describes January to December but is known some time in February. A correction is a new row with a later `known_at`; the old row stays, because it's what people believed until then.

`pitstore.model.validate` refuses rows that break the rules: a time without a zone, NaN, an unknown field, a price known before it was published, or a year's income known before the year was over.

### When something counts as known

Sources rarely say when they published a value, so `configs/policies.yaml` has a rule for each of them:

| Data | Known at |
|---|---|
| Daily prices from Tiingo | 20:00 on the session, where the exchange is. Until then exchanges may still correct them |
| Synthetic prices | 18:00 on the session, New York time |
| Company reports | The moment the SEC accepted the filing. Without one, the end of the filing date |
| USD/CAD | 16:30 in New York |
| Splits and dividends from Tiingo | The opening of the ex-date |

A clock time that happens twice in autumn, or never in spring, takes the later reading. Too late hides a value for an hour. Too early would show the future.

## The as-of rule

A question has a moment, `asof`. Only rows with `known_at <= asof` take part. Among them:

- **The newest value** has the latest `valid_from`, then the latest `known_at`, then the highest `ingest_id`. If that row is null, so is the answer: it doesn't fall back to an older value.
- **A history** has one value for each `valid_from`, chosen in the same way.
- **A universe** has the entities whose newest known membership covers the day it is in New York at `asof`. An entity that left later is still in it.

`pitstore.testing.MemoryView` does this with plain loops. It's slow and easy to check by eye. The fast version, `pitstore.query.SnapshotView`, is compared with it on random rows from `pitstore.testing.questions`, which are full of ties, corrections and withdrawals.

Features never see the store. They get a view that has already dropped everything that wasn't known yet, and `pitstore.registry.feature` holds them to the inputs they declare. So a leak from the future would need a mistake in one small place.

## Adjusted prices

Prices are stored as they were traded. An adjusted price depends on when you ask, because it uses the splits and dividends known by then. Stored adjusted prices would contain the future.

The adjusted price of session `s`, where `s0` is the session of the newest known close:

```text
close_adj(s) = close(s) × the product of f(e)
               over actions e with s < ex-date of e <= s0 and known_at of e <= asof

split, r new shares for one old:   f = 1 / r
dividend D per share:              f = 1 − D × r / (raw close of the session before the ex-date)
                                   where r is the ratio of a split on the same day, otherwise 1
```

An announced split whose ex-date hasn't come yet changes nothing, because prices are still in old shares.

### Worked example

A 2-for-1 split and a dividend of 0.50 per new share both have their ex-date on Wednesday. They're announced on Tuesday afternoon. This is what each evening shows:

| Session | Raw close | Asked on Monday | Asked on Tuesday | Asked on Thursday |
|---|---|---|---|---|
| Monday | 100.00 | 100.0000 | 100.0000 | 49.5098 |
| Tuesday | 102.00 | unknown | 102.0000 | 50.5000 |
| Wednesday | 50.50 | unknown | unknown | 50.5000 |
| Thursday | 51.00 | unknown | unknown | 51.0000 |

From Thursday, the split gives a factor of 1 / 2. The dividend gives 1 − 0.50 × 2 / 102 = 0.990196, since one old share received 1.00. Monday is then 100 × 0.5 × 0.990196 = 49.5098. On Tuesday evening the split is known but hasn't happened, so nothing changes yet.

A test computes this table from rows.

## Files

```text
<root>/data/<dataset>/<group>/<year>/<ingest_id>.parquet
<root>/raw/<ingest_id>/...                what the source sent, unchanged
<root>/ingests/<ingest_id>.json           source, settings, row counts, files
<root>/snapshots/<snapshot_id>.json       the manifest
<root>/LATEST                             id of the newest build
<root>/derived/<feature>/<key>.parquet    stored features, which can be deleted
```

The root is a folder, or a bucket and prefix on S3. Files are only ever added. A **snapshot** is a manifest: a sorted list of files with their SHA-256. The SHA-256 of the manifest is the snapshot's id, so the id stands for every byte below it.

That only works if the same rows always give the same bytes. `pitstore.parquet.write_table` is the only way a file is made. It sorts the rows and fixes everything the format leaves open, and no clock time, host name or absolute path goes into any file. Hashes in `tests/golden` are checked on Linux x64, Linux ARM and macOS ARM. A new version of PyArrow writes its own version number into files, so it's pinned exactly, and existing snapshots keep their ids because their files aren't rewritten.

### A new build reads only what's new

A build starts from the newest manifest and reads only the files of later ingests, so its time depends on what arrived and not on the size of the store. The id is the same as if it had read everything, because it still stands for every file. The price is that a normal build doesn't notice when an old file was changed. `verify` does, since the manifest keeps the hash the file should have. [Storage](storage.md#what-a-build-reads) has the details, and how to compare two snapshots.

### On S3

Everything above `storage/` works the same on S3, and the same ingests give the same id. So a snapshot can be built in one place and checked in another.

Never replacing a file is weaker there. A folder refuses a name that's taken. PyArrow's S3 client can't ask for that, so the store looks first and then writes, while it holds a lock. That protects against other pitstore processes, but not against other tools that write to the bucket. [Storage](storage.md#on-s3) lists all differences.

## Lineage

`pitstore.query.lineage.lineage` says what an answer depended on. It asks the question again and notes which ingests decided something that was read, down to the raw files of each. A list written down with the result could be wrong; this one can be checked: without all other ingests the answer has to be the same, and the tests compare exactly that on random rows.

## Stored features

A feature can be worked out once for every entity and kept in `derived/`. That's safe only if an old value can never pass for a new one, so nothing is ever marked as out of date. Instead, the name of the file is a hash of everything the value depends on: the snapshot, the moment, the code of the feature and of all it uses, the code that reads the store, the versions of the libraries, and the kind of machine. If one of them changes, the name is another one and the value is calculated again.

`derived/` isn't part of a snapshot, because everything in it can be worked out again. `repro` never reads it. [Features](features.md#stored-features) has the details and the limits.

## Over HTTP

`pitstore serve` answers the two questions of `PitStore` for programs that aren't Python. It calls the same class, so there is no second as-of rule. Answers are Arrow streams and name the snapshot they came from.

The server has no accounts and no encryption. That's why it only listens on `127.0.0.1`, and why there's no option to change it. [The web API](service.md) has the requests, the refusals and the limits.

## How data moves

```mermaid
flowchart LR
    synthetic[Synthetic data] --> append
    sources[SEC, Bank of Canada, Tiingo] --> append
    append[Append new files] --> build[Build a snapshot]
    build --> view[As-of view: one snapshot, one moment]
    view --> features[Features]
    features --> results[Python, files or HTTP]
```

## Parts

| Part | What it does | State |
|---|---|---|
| `model.py`, `errors.py` | The row, the fields and what is refused | built |
| `policies.py` | When each source's data counts as known | built |
| `parquet.py` | Byte-stable files | built |
| `layout.py`, `manifest.py` | Where files go, and what a snapshot is | built |
| `interfaces.py` | What the parts expect of each other | built |
| `registry.py` | The `@feature` decorator | built |
| `synthetic.py` | [Seeded data with traps](synthetic.md) | built |
| `testing.py` | The slow, correct view and random rows | built |
| `storage/` | [Appending files; building, verifying and comparing snapshots, in a folder or on S3](storage.md) | built |
| `query/` | [Values, histories, corporate actions and universes as of a moment](queries.md), and [lineage](queries.md#lineage) | built |
| `store.py` | [`PitStore`, one class for every question](queries.md) | built |
| `calendars.py`, `corpactions/` | [Sessions and adjusted prices](features.md) | built |
| `features/` | [Ten features](features.md#the-ten-features), and [storing them](features.md#stored-features) | built |
| `ingest/` | [Prices from Tiingo, reports from the SEC, USD/CAD from the Bank of Canada](ingestion.md) | built |
| `cli.py`, `qa.py` | [Commands and the quality report](cli.md) | built |
| `repro.py` | [Repeatable runs from a snapshot id](cli.md#repeatable-runs) | built |
| `service/` | [The web API and its Python client](service.md) | built |
| `bench.py` | [Measuring the speed](queries.md#speed) | built |

## Why it's built this way

| Choice | Instead of | Why |
|---|---|---|
| One row shape for everything | A table for each kind of data | One as-of rule and one set of tests |
| Plain Parquet and a manifest | A DuckDB file, Iceberg or DuckLake | Files that hash the same every time. Table formats add clock times and ids of their own |
| A window query for one moment | An as-of join | The rule for ties is written out, and `known_at` can't be forgotten |
| Adjusting when reading | Storing adjusted prices | Stored ones contain the future |
| A hash of the code in the name of a stored value | Deleting stored values when something changes | Nobody has to remember it, and an old value can't be found |
| Working lineage out when it's asked | Writing it down with each answer | It can be tested, and answers stay plain tables |
| Arrow streams over HTTP | JSON | Types and nulls arrive as they were, and most languages can read them |

## Known limits

- **`known_at` is often a rule and not a fact.** Price history downloaded today is given the time it would have been published. If the provider corrected it since, the correction looks as if it had always been there.
- **Tiingo gives no announcement dates.** Its splits and dividends count as known when the ex-date opens, which is later than they really were.
- **The list of real companies has survivorship bias.** `configs/universe_us_large.yaml` was made on 22 December 2026 from companies that are large on that day. Those that failed, shrank or were bought are missing, so it can't show whether a strategy would have worked. The synthetic universe has companies that leave.
- **Tickers change.** Entities are tickers from a fixed list, and renames aren't followed.
- **Only US dollars, Canadian dollars and daily data.**
- **Synthetic data proves nothing about markets.** It's there to test the rules.
