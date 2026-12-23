# pitstore

pitstore stores every research datum with two clocks (the time it describes and the time it became known) and answers every query as of a moment in history: prices adjusted only for splits known by then, fundamentals only from filings accepted by then, universes only with members known by then. Builds are content-hashed snapshots, so any study can be rerun bit-for-bit. Lookahead isn't a code-review comment here; it's a failing test.

## The lookahead trap

A backtest usually reads prices that were adjusted later and company figures that were corrected later. Here is the same question answered that way, by pitstore, and by hand:

```bash
uv run python examples/lookahead_trap_demo.py
```

```text
What was known about ACME on 2018-06-04 at 23:00 UTC?

                                   usual way  pitstore   by hand
close of 4 June, adjusted              50.00    100.00    100.00  <- the usual way saw the future
net income of 2017, in millions        80.00    120.00    120.00  <- the usual way saw the future

What was known about ACME on 2018-08-31 at 23:00 UTC?

                                   usual way  pitstore   by hand
close of 4 June, adjusted              50.00     50.00     50.00
net income of 2017, in millions        80.00     80.00     80.00

The split was announced on 5 June and the income restated on 10 August. A backtest
that used either on 4 June traded on news from the future.

pitstore matches every value worked out by hand.
```

## Install

With Python 3.12, `pip install pitstore` gives you the `pitstore` command and the Python package. For the examples and the tests on this page, get the project itself:

You need [uv](https://docs.astral.sh/uv/) 0.13.1 or newer. It fetches Python 3.12 by itself.

```bash
git clone https://github.com/broiisapro/pitstore.git
cd pitstore
uv sync --frozen
```

On a Mac with Apple silicon, uv can pick a Python built for Intel if one is installed. That one runs under Rosetta, where Polars can lose data without an error, so pitstore [doesn't start](https://github.com/broiisapro/pitstore/blob/main/docs/cli.md#under-rosetta) there. This makes the environment again with the right one:

```bash
uv venv --clear --python cpython-3.12-macos-aarch64-none
uv sync --frozen
```

Tests need no network and no keys. `.env.example` lists the settings that the SEC and Tiingo sources use. [Real data](https://github.com/broiisapro/pitstore/blob/main/docs/cli.md#real-data) shows how to use them.

## From Python

First fill a store with made-up market data and build a snapshot. It prints the id of the ingest and the id of the snapshot:

```bash
uv run pitstore ingest synthetic --seed 7 --entities 200 --years 15 --root ./store
uv run pitstore build --root ./store
```

```text
000001-synthetic-082855ac
42404bc3f87ebee66bed9082d0449935dbea214c1538f7ae3c20f3006ed49d1b
```

Then start Python with `uv run python`, so that it finds pitstore, and ask it:

```python
from datetime import date
from pitstore.store import PitStore

pit = PitStore("store")
evening, years_later = "2013-08-13T22:00:00Z", "2018-06-29T22:00:00Z"
fields = ["close_adj", "ret_21d", "book_to_market"]
print(pit.features(universe="synth_all", fields=fields, asof=years_later).head(3))
for asof in (evening, years_later):
    print(pit.history("SYN000009", "close_adj", date(2013, 8, 12), date(2013, 8, 13), asof=asof))
```

```text
shape: (3, 4)
┌───────────┬───────────┬───────────┬────────────────┐
│ entity_id ┆ close_adj ┆ ret_21d   ┆ book_to_market │
│ ---       ┆ ---       ┆ ---       ┆ ---            │
│ str       ┆ f64       ┆ f64       ┆ f64            │
╞═══════════╪═══════════╪═══════════╪════════════════╡
│ SYN000001 ┆ 283.96    ┆ 0.062486  ┆ 0.151967       │
│ SYN000002 ┆ 198.73    ┆ 0.138919  ┆ 0.122577       │
│ SYN000004 ┆ 25.34     ┆ -0.085529 ┆ 2.743564       │
└───────────┴───────────┴───────────┴────────────────┘
shape: (2, 3)
┌───────────┬────────────┬────────┐
│ entity_id ┆ day        ┆ value  │
│ ---       ┆ ---        ┆ ---    │
│ str       ┆ date       ┆ f64    │
╞═══════════╪════════════╪════════╡
│ SYN000009 ┆ 2013-08-12 ┆ 430.66 │
│ SYN000009 ┆ 2013-08-13 ┆ 431.39 │
└───────────┴────────────┴────────┘
shape: (2, 3)
┌───────────┬────────────┬────────────┐
│ entity_id ┆ day        ┆ value      │
│ ---       ┆ ---        ┆ ---        │
│ str       ┆ date       ┆ f64        │
╞═══════════╪════════════╪════════════╡
│ SYN000009 ┆ 2013-08-12 ┆ 143.553333 │
│ SYN000009 ┆ 2013-08-13 ┆ 143.796667 │
└───────────┴────────────┴────────────┘
```

The last two tables are the same two days. SYN000009 split three for one the next day. Whoever asks later gets the old prices divided by 3; whoever asked that evening couldn't. [Queries](https://github.com/broiisapro/pitstore/blob/main/docs/queries.md) and [features](https://github.com/broiisapro/pitstore/blob/main/docs/features.md) have the rest, and the [command line](https://github.com/broiisapro/pitstore/blob/main/docs/cli.md) asks the same questions from a terminal.

## Runs you can repeat

A question in a file and a snapshot id always give the same files. Here more data arrives between two runs, and the result doesn't change:

```bash
ask() { uv run pitstore repro --root ./store --snapshot 42404bc3 --query examples/momentum_query.yaml --out "$1"; }
ask run1
uv run pitstore ingest synthetic --seed 8 --entities 20 --years 15 --root ./store
uv run pitstore build --root ./store
ask run2
diff -r run1 run2 && echo "run1 and run2 are identical"
```

```text
000002-synthetic-c239a606
2bbfebbd9443a607d514f098b3f052b8f1615ada4f2164089e28ed48c84653d1
run1 and run2 are identical
```

The second build only read the new files. `examples/momentum_study.py` is a whole study done this way.

## Where an answer came from

`lineage` lists the features an answer used, the stored fields those may read, and every ingest that had a say in it. For real sources it also lists the raw files with their SHA-256; made-up data has none.

```bash
uv run pitstore lineage --root ./store --snapshot 42404bc3 --query examples/momentum_query.yaml
```

```text
snapshot 42404bc3f87ebee66bed9082d0449935dbea214c1538f7ae3c20f3006ed49d1b

features and what they read:
  mkt_cap: close, shares_outstanding, split
  ret_252d_skip21: close, dividend, split
  vol_63d: close, dividend, split

stored fields:
  none

ingests and their raw files:
  000001-synthetic-082855ac (entities=200, seed=7, years=15)
```

`uv run pitstore snapshot diff --root ./store 42404bc3 2bbfebbd` compares two snapshots: which files were added, and for each field how many rows are new and how many of them are corrections.

## On S3

A store can be in a bucket instead of a folder. The same data gives the same snapshot id. To try it on your machine you need Docker:

```bash
docker compose up -d --wait s3
export AWS_ACCESS_KEY_ID=local-test-only AWS_SECRET_ACCESS_KEY=local-test-only
uv run pitstore ingest synthetic --seed 7 --entities 200 --years 15 --root s3://pitstore/store --config configs/s3.yaml
uv run pitstore build --root s3://pitstore/store --config configs/s3.yaml
docker compose down
```

This prints `42404bc3…` again. `docker compose down` deletes the local server and everything in it. [Storage](https://github.com/broiisapro/pitstore/blob/main/docs/storage.md#on-s3) says how to use another server, and what is weaker there than in a folder.

## Over HTTP

Programs in other languages can ask a server on the same machine. The answers are Arrow streams, and Python has a client for them:

```bash
uv run pitstore serve --root ./store
```

```bash
uv run python examples/client_demo.py   # in a second terminal
```

The server has no accounts and no encryption, so it only listens on `127.0.0.1`. [The web API](https://github.com/broiisapro/pitstore/blob/main/docs/service.md) has the requests and their limits.

## Speed

| Question | First, ms | Median, ms | Worst, ms | Target |
|---|---|---|---|---|
| 10 features of 500 entities at one moment | 311 | 165 | 186 | below 300: met |
| 8 stored fields of 500 entities at one moment | 77 | 84 | 114 | none |
| `close_adj` of one entity, 5031 days | 61 | 55 | 163 | below 100: met |
| `close` of one entity, 5031 days | 24 | 23 | 26 | none |

```bash
uv run pitstore ingest synthetic --root speed --seed 7 --entities 550 --years 20
uv run pitstore build --root speed
uv run pitstore bench --root speed
```

Measured on 22 December 2026 on an Apple M5 with 10 cores and 32 GB, at a load of 8 to 9. The store has 5.6 million rows. [How it was measured](https://github.com/broiisapro/pitstore/blob/main/docs/queries.md#speed).

### With stored features

Features that are asked for again and again can be worked out once and kept in the store:

```bash
uv run pitstore materialize --root ./store --fields ret_21d,vol_63d --asof 2018-06-29T22:00:00Z
```

`PitStore`, `query` and the web API then read them, and the answers are the same to the last bit. A stored value counts only for the same snapshot, the same moment and the same code, so a change in any of them means calculating again. This is the difference on 1,000 made-up companies over 25 years, 12.7 million rows in 53 MB:

| Question | Calculated, ms | Worst | Stored, ms | Worst |
|---|---|---|---|---|
| 10 features of 950 entities at one moment | 390 | 541 | 29 | 38 |
| `ret_252d_skip21` of 950 entities at one moment | 242 | 436 | 10 | 18 |
| 3 features of 950 entities at each of 12 month ends | 3454 | 4232 | 120 | 139 |

```bash
uv run python -m pitstore.bench --scale
```

Medians of 10 runs, on the same machine and day. The command makes the store, needs up to about 8 GB of memory and deletes the store at the end. [More about it](https://github.com/broiisapro/pitstore/blob/main/docs/queries.md#with-1000-companies-over-25-years).

## How it works

```mermaid
flowchart LR
    synthetic[Synthetic data] --> append
    sources[SEC, Bank of Canada, Tiingo] --> append
    append[Append new files] --> build[Build a snapshot]
    build --> view[As-of view: one snapshot, one moment]
    view --> features[Features]
    features --> results[Python, files or HTTP]
```

Rows are only ever added. A correction is a new row with a later `known_at`, and the old one stays, because it's what people believed until then. Prices are stored as they were traded and adjusted when they're read. [Architecture](https://github.com/broiisapro/pitstore/blob/main/docs/architecture.md) explains the two clocks, the rule for ties and why it's built this way. [Storage](https://github.com/broiisapro/pitstore/blob/main/docs/storage.md) covers the files, [ingestion](https://github.com/broiisapro/pitstore/blob/main/docs/ingestion.md) the sources and [synthetic data](https://github.com/broiisapro/pitstore/blob/main/docs/synthetic.md) the made-up market with its traps.

## Known limits

- **When something became known is often a rule and not a fact.** Old prices downloaded today get the time at which they would have been published. If the provider corrected one since, the correction looks as if it had always been there.
- **The list of real companies has survivorship bias.** It holds companies that are large in December 2026, so it can't show whether a strategy would have worked. Only the synthetic universe has companies that leave.
- **The Tiingo source hasn't been run against the live service yet,** only against invented answers. The SEC source has for three companies, and the Bank of Canada source for its whole series, both on 22 December 2026 at commit `2dc9800`.
- **S3 has only been tested on a local server,** SeaweedFS, and not on Amazon's.
- **Splits and dividends from Tiingo are known from the ex-date on,** because it gives no announcement dates.
- **Daily data in US and Canadian dollars only,** and every session is New York's.
- **Made-up data proves nothing about markets.** It's there to test the rules.

## Data licences

The code is under the MIT licence. The data isn't part of it:

| Source | What its terms say | In this repository |
|---|---|---|
| [SEC](https://www.sec.gov/about/privacy-information) | May be copied and passed on, naming the SEC as the source. At most 10 requests a second | A few recorded answers, for tests |
| [Bank of Canada](https://www.bankofcanada.ca/terms/) | May be copied and passed on, naming the bank as the source and saying what was changed | One recorded answer, unchanged, for tests |
| [Tiingo](https://www.tiingo.com) | Needs your own key, and its data may not be shared | Nothing. The test file is invented |

Terms change, so read them before you share a store with real data in it.

## Checks

```bash
uv sync --frozen
uv run ruff check . && uv run ruff format --check .
uv run mypy pitstore
uv run pytest -q
```

CI runs the same four on every pull request, with the tests on Linux x64, Linux ARM and macOS ARM, and the storage tests on an S3 server as well.

`tests/core/test_readme.py` runs the commands on this page and compares what they print. `scripts/check_phase1.sh` clones the project into a temporary folder and runs everything the first release promises. `scripts/check_phase2.sh` does the same for S3, lineage, the web API and later builds, and needs Docker. `scripts/check_phase3.sh` does it for a large store and stored features, and needs about 7 GB of memory.

[Changes](https://github.com/broiisapro/pitstore/blob/main/docs/changes.md) lists what is new in each version.

## Licence

MIT. See [LICENSE](https://github.com/broiisapro/pitstore/blob/main/LICENSE).
