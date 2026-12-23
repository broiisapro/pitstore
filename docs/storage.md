# Storage

A store is a folder of Parquet files that are written once and never changed. The [architecture page](architecture.md) shows the folders and the row format.

```python
from pitstore.storage import open_storage
from pitstore.synthetic import generate

storage = open_storage("my-store")
rows = generate(seed=7, entities=20, years=5)
ingest_id = storage.append("synthetic", rows, settings={"seed": "7"})
snapshot = storage.build()

storage.verify(snapshot)  # [] means that every byte is what it was
prices = storage.dataset(snapshot, "facts", "price")  # a PyArrow dataset
```

Here `ingest_id` is `000001-synthetic-43064df8` and `snapshot` starts with `17e65ece495d`, on every machine.

It works on Linux and macOS, on a file system with hard links. Stores on S3 are planned.

## Appending

`append(source, rows, raw, settings)` takes rows in `SOURCE_SCHEMA`, which has no `ingest_id`, and does this:

1. Refuses rows that break the rules, an empty table, rows whose `source` isn't the one named, settings that aren't text and raw files that aren't bytes. Nothing is written then.
2. Waits for its turn. Only one process writes to a store at a time.
3. Looks for the same rows from the same source. If they're there, it returns their id and writes nothing, even if `raw` or `settings` are different this time. The order of the rows doesn't matter.
4. Gives the next id: a number that goes up by one, the source, and the start of the hash of the rows, such as the one above.
5. Writes `raw` as it is, then one Parquet file for each group and year, and the record last.

The record, `ingests/<ingest_id>.json`, holds the source, the settings, the number of rows and their hash, and every file with its SHA-256. It has no clock time or host name, so the same calls in the same order give the same files in any folder on any machine. `settings` are stored as they're given: don't put keys, times or local paths in them.

`ingests()` lists the ids, oldest first, and `record(ingest_id)` gives one record. Files in `ingests/` or `snapshots/` that aren't named like an id are ignored.

## Snapshots

`build()` lists the data files and the record of every ingest with their SHA-256. That list is the manifest, and its own SHA-256 is the snapshot's id. The same ingests in the same order give the same id in any folder on any machine. Building twice without a new ingest gives the same snapshot.

A later ingest only adds files, so it doesn't change an older snapshot or what it answers.

| Method | What it gives |
|---|---|
| `snapshots()` | All ids, in alphabetical order |
| `resolve(None)`, `resolve(prefix)` | The id of the newest build, or the full id for 8 or more characters of it |
| `manifest(snapshot)` | The files, their hashes and their rows |
| `verify(snapshot)` | A list of problems. Empty means verified |
| `dataset(snapshot, dataset, group)` | The rows of one group. A group without files is empty |

`verify` reads every file and names each one that's missing, that changed, or that is damaged and can't be read any more. It doesn't check `raw/`, which isn't part of a snapshot; the records hold those hashes.

### What a build reads

`build` starts from the newest snapshot and reads only the files that came after it, so its time depends on what's new and not on the size of the store. The id is the same as if it had read everything.

It raises `DamagedStore` if a new file isn't what its record says, or if any file of the newest snapshot is missing, because a new id would hide that. Put the file back to go on.

A file that was changed after the newest snapshot isn't noticed by a normal build. The new snapshot keeps the hash that the file should have, so `verify` still names it. `build(full=True)` reads every file and refuses such a store.

`dataset` only opens files and doesn't hash them. Run `verify` first if the files may have been touched.

## Comparing two snapshots

`diff(storage, a, b)` says what `b` has that `a` doesn't, and the other way round:

```python
from pitstore.storage import diff

storage.append("synthetic", generate(seed=8, entities=20, years=5))
print("\n".join(diff(storage, snapshot, storage.build()).lines()))
```

The result has the files that were added and removed, and for each field the number of rows added and removed and how many of the added ones are corrections. A correction is a row for an entity, field and `valid_from` that `a` has already, with another value or another `valid_to` than the newest version there. The same value sent again isn't one.

Files are taken as the manifests list them. `verify` is what checks them.

## What happens in a crash

This is about a process that dies or is killed, which the tests cover at every step.

- **An ingest exists once its record does.** `ingests()` lists only complete ones. Data files without a record don't count.
- **A file has its name only when it's complete.** It's written as `.new` and then linked to its real name, which fails if that name is taken. So a stored file is never replaced or half written.
- **Repeating the call is safe.** It gets the same id, clears what the crash left under that id, and the store ends up the same as if nothing had happened. These are the only files that are ever removed.
- **The lock goes away with its process.** The file `.lock` stays, and that's fine.

- **`LATEST` changes last.** If `build` dies first, the newest snapshot is still the one before.

If other rows are added after a crash instead, the files it left stay in `data/` and `raw/` and are ignored.

**A power failure isn't covered.** Each file's content is flushed to the disk, but the folders aren't, and it hasn't been tested. A record could survive while a file it names is lost. `build` and `verify` would then name the missing file.
