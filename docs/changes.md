# Changes

Snapshot ids haven't changed: the same data gives the same id in every version so far, and an old store can be used as it is.

## 1.1.1

- On a store without [stored features](features.md#stored-features), the first question about features no longer reads the code of pitstore for their key.
- The [scale test](queries.md#with-1000-companies-over-25-years) needs up to about 8 GB of memory, not 6, and can go slightly over its limit of 8 GB.
- What is known about [Intel Linux containers](cli.md#under-rosetta) on a Mac with Apple silicon. Use an ARM image there.

## 1.1.0

**New commands**

- `lineage` says what an [answer depended on](cli.md#where-an-answer-came-from), down to the raw files.
- `snapshot diff` [compares two snapshots](cli.md#what-changed).
- `serve` runs the [web API](service.md).
- `materialize` [stores features](cli.md#stored-features), so that they aren't calculated again.
- `bench` times [typical questions](queries.md#speed).

Version 1.0.0 already had all of these but `materialize` in Python.

**Stores on S3**

- Every command takes `--config`, a file with the [address of the S3 server](storage.md#on-s3). So do `PitStore`, `serve` and `repro.run` in Python.

**Features**

- Computed values can be [stored](features.md#stored-features). `PitStore.features`, `query` and the web API use them by themselves, and the answers are the same. `repro` always calculates.
- A feature can be [made from other features](features.md#features-that-use-features).
- Each feature has a [hash of its code](features.md#code-hash), so a stored value is never used after the code changed. The same goes for the code that reads the store, and for another version of pitstore or its libraries: the value is calculated once more.

**Macs with Apple silicon**

- pitstore doesn't start on a Python built for Intel, because [Polars can lose data under Rosetta](cli.md#under-rosetta) without an error. Version 1.0.0 is affected too and doesn't say so. If `python -c "import platform; print(platform.machine())"` prints `x86_64` on such a Mac, make the environment again with a native Python and work your results out again. Rows are stored without Polars, so the store can stay. To make sure, ingest the same data into an empty folder and build: the snapshot id should be the same.

**Checks**

- `scripts/check_phase2.sh` and `scripts/check_phase3.sh` run the parts above in a fresh clone.
- `python -m pitstore.bench --scale` times [1,000 companies over 25 years](queries.md#with-1000-companies-over-25-years).

## 1.0.0

The first release: data with two clocks, snapshots, queries as of a moment, ten features, the quality report and repeatable runs.
