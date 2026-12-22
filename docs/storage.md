# Storage

A store is a folder of Parquet files that are written once and never changed. The [architecture page](architecture.md) shows the folders and the row format.

```python
from pitstore.storage import open_storage
from pitstore.synthetic import generate

storage = open_storage("my-store")
rows = generate(seed=7, entities=20, years=5)
ingest_id = storage.append("synthetic", rows, settings={"seed": "7"})
storage.ingests()  # [ingest_id]
```

It works on Linux and macOS, on a file system with hard links. Building snapshots, and stores on S3, are planned.

## Appending

`append(source, rows, raw, settings)` takes rows in `SOURCE_SCHEMA`, which has no `ingest_id`, and does this:

1. Refuses rows that break the rules, an empty table, and rows whose `source` isn't the one named. Nothing is written then.
2. Waits for its turn. Only one process writes to a store at a time.
3. Looks for the same rows from the same source. If they're there, it returns their id and writes nothing, even if `raw` or `settings` are different this time. The order of the rows doesn't matter.
4. Gives the next id: a number that goes up by one, the source, and the start of the hash of the rows, such as `000001-synthetic-f00cd8ec`.
5. Writes `raw` as it is, then one Parquet file for each group and year, and the record last.

The record, `ingests/<ingest_id>.json`, holds the source, the settings, the number of rows and their hash, and every file with its SHA-256. It has no clock time or host name, so the same calls in the same order give the same files in any folder on any machine. `settings` are stored as they're given: don't put keys, times or local paths in them.

## What happens in a crash

- **An ingest exists once its record does.** `ingests()` lists only complete ones. Data files without a record don't count.
- **A file has its name only when it's complete.** It's written as `.new` and then linked to its real name, which fails if that name is taken. So a stored file is never replaced or half written.
- **Repeating the call is safe.** It gets the same id, clears what the crash left under that id, and the store ends up the same as if nothing had happened. These are the only files that are ever removed.
- **The lock goes away with its process.** The file `.lock` stays, and that's fine.

If other rows are added after a crash instead, the files it left stay in `data/` and `raw/` and are ignored.
