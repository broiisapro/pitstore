# Command line

`pitstore` runs the parts of the store from a terminal. Start it with `uv run pitstore`, or `python -m pitstore`. `--help` works after every command.

```bash
uv run pitstore ingest synthetic --seed 7 --entities 200 --years 15 --root ./store
uv run pitstore build --root ./store
uv run pitstore snapshot verify --root ./store
uv run pitstore qa --root ./store
```

The third line prints `verified`, and the last one a [report](#quality-report).

| Command | What it does | What it prints |
|---|---|---|
| `ingest synthetic` | Adds [made-up market data](synthetic.md). `--seed`, `--entities` and `--years` are 7, 200 and 15 unless you say otherwise | The id of the ingest |
| `ingest boc` | Adds the Bank of Canada's rates for US dollars. `--start`, `--end` | The id of the ingest |
| `ingest sec` | Adds figures from company reports. `--tickers`, `--universe` | The id of the ingest |
| `ingest tiingo` | Adds prices, splits and dividends. `--tickers`, `--universe`, `--start`, `--end`, `--cache` | The id of the ingest |
| `build` | Makes a [snapshot](storage.md#snapshots) of everything ingested so far | Its id and nothing else |
| `snapshot list` | Lists the snapshots in alphabetical order | One id per line, with `newest` after the last one built |
| `snapshot show` | Shows what a snapshot holds | A line with the totals, then the SHA-256, rows and path of every file |
| `snapshot verify` | Reads every file and compares its SHA-256 | `verified`, or one line per problem |
| `snapshot diff` | [Compares two snapshots](#what-changed) | The files and the rows per field that only one of them has |
| `query` | Answers a [question](#questions) with what was known at a moment | The answer as CSV, unless `--out` names a file |
| `repro` | Answers a [question in a file](#repeatable-runs) into a folder, the same way every time | Nothing |
| `materialize` | [Stores features](#stored-features) for every entity. `--fields`, `--asof` with one or more moments | How many it calculated and how many were there already |
| `bench` | Times [typical questions](queries.md#speed) on a store with synthetic data. The targets are meant for the store described there, and a larger one can miss them | A table with milliseconds |
| `lineage` | Says what an [answer depended on](#where-an-answer-came-from) | The snapshot, features, stored fields, ingests and raw files |
| `serve` | Runs the [web API](service.md) on this computer until you press Ctrl-C. `--port` is 8808 unless you say otherwise | Nothing; the address goes to standard error |
| `qa` | Checks every row of a snapshot | The [report](#quality-report) |

Every command needs `--root`, the folder of the store or [its place on S3](#a-store-on-s3). `ingest` makes the folder if it isn't there. `show` and `verify` take `--id` with a snapshot id or its first 8 or more characters, and use the newest snapshot without it. `query`, `materialize`, `lineage`, `qa` and `repro` call the same option `--snapshot`, and `repro` always needs it. `serve` needs the packages of the extra: `uv sync --extra serve`.

Ingesting the same rows again changes nothing and prints the first id.

## Questions

```bash
uv run pitstore query --root ./store --universe synth_all --fields close_adj,ret_21d,book_to_market --asof 2018-06-29T22:00:00Z --out answer.parquet
```

There is one row per entity, sorted, and one column per field. What wasn't known is empty. [Queries](queries.md) explains the answers.

| Option | Meaning |
|---|---|
| `--universe` or `--entities` | Who to ask about: a universe's members at that moment, or names like `SYN000001,SYN000002` |
| `--fields` | Stored fields and [features](features.md), in the order you want them |
| `--asof` | The moment, with a time zone. `Z` is UTC |
| `--lookback` | Leaves out values older than this many days |
| `--snapshot` | The snapshot to ask. Without it, the newest |
| `--out` | A `.parquet` or `.csv` file, replaced if it's there |

- **Numbers are rounded to 10 significant digits,** printed or saved. Processors can differ in the last bits of a sum, and this way the files are the same everywhere. `PitStore` in Python doesn't round.
- **The snapshot's full id goes to standard error.** Keep it with the answer to get the same one later.
- **Files aren't hashed for each question.** Run `snapshot verify` if they may have been touched.

## Stored features

```bash
uv run pitstore materialize --root ./store --fields ret_21d,vol_63d --asof 2018-06-29T22:00:00Z,2018-07-31T22:00:00Z
```

This works out both features at both moments, for every entity in the snapshot, and keeps the values in the store. `query`, `serve` and `PitStore` then read them instead of calculating them, and the answers are the same. It helps only for exactly these moments, and not with a `--lookback`. What's there already isn't calculated again, so the command can be repeated after an interruption. [Features](features.md#stored-features) says when a stored value is used.

## Repeatable runs

```bash
uv run pitstore repro --root ./store --snapshot 42404bc3 --query examples/momentum_query.yaml --out result
```

The same question about the same snapshot gives the same files, byte for byte, in any folder with the same version of pitstore. The tests check that on Linux with Intel and ARM processors and on a Mac with Apple silicon. A Mac with an Intel processor isn't tested. Rows that were ingested later don't change them. The folder holds:

| File | What it is |
|---|---|
| `result.csv` | One row per moment and entity, sorted, rounded to 10 significant digits |
| `query.yaml` | The question, always written the same way |
| `snapshot.txt` | The full id of the snapshot |

`repro` hashes every file of the snapshot first and stops if one was changed. It works every feature out again, also ones with [stored values](features.md#stored-features), because those aren't part of the snapshot. It replaces its own files from an earlier run, and refuses a folder that holds anything else. Only Finder's `.DS_Store` is ignored; it stays there, and `diff -r` shows it.

The question is a YAML file, like [`examples/momentum_query.yaml`](../examples/momentum_query.yaml):

| Key | Meaning |
|---|---|
| `universe` or `entities` | A universe's name, or a list of entities. Put `"ON"` and `"NO"` in quotes, or YAML reads them as true and false |
| `fields` | A list of stored fields and features |
| `asof` | A moment with a time zone, or a list of them |
| `lookback` | Optional. Leaves out values older than this many days |

Any other key is refused, so a typing mistake can't change the question silently. In Python the same is `pitstore.repro.run(root, snapshot, Query.load(path))`.

## Where an answer came from

```bash
uv run pitstore lineage --root ./store --snapshot 42404bc3 --query examples/momentum_query.yaml
```

```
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

The question is a file like the one for `repro`. An ingest from a real source is followed by its raw files with their SHA-256. [Queries](queries.md#lineage) says exactly what counts as used.

## What changed

```bash
uv run pitstore ingest synthetic --seed 8 --entities 20 --years 15 --root ./store
uv run pitstore build --root ./store
uv run pitstore snapshot diff 42404bc3 2bbfebbd --root ./store
```

Here `42404bc3` is the snapshot from the top of this page and `2bbfebbd` the one that `build` has just printed. The last line prints what the second snapshot has that the first hasn't, and the other way round: first the files, then the rows of each field. Without a second id it takes the newest snapshot. A row counts as a correction if it changes a value the first snapshot already has.

## A store on S3

```bash
docker compose up -d --wait s3
export AWS_ACCESS_KEY_ID=local-test-only AWS_SECRET_ACCESS_KEY=local-test-only
uv run pitstore ingest synthetic --root s3://pitstore/store --config configs/s3.yaml
uv run pitstore build --root s3://pitstore/store --config configs/s3.yaml
docker compose down
```

The same ingests give the same snapshot id as in a folder. `--config` names a file with the address of the S3 server, and every command takes it. Without it the address comes from `AWS_ENDPOINT_URL`. On AWS itself neither is needed. [Storage](storage.md#on-s3) explains the file, the keys and what is weaker than in a folder.

## Examples

```bash
uv run python examples/lookahead_trap_demo.py
uv run python examples/momentum_study.py --root ./store --snapshot 42404bc3 --out study
```

- **[`lookahead_trap_demo.py`](../examples/lookahead_trap_demo.py)** needs no store. It asks what was known about one company before a split and a restated income, and prints the usual way, pitstore and the value worked out by hand next to each other. Its few rows are in the file. It exits with 1 if pitstore gets one wrong.
- **[`momentum_study.py`](../examples/momentum_study.py)** ranks the members of `synth_all` each month by their past year and follows them for a month. It buys at the close of the next session, because the close it ranks by is only known after trading ends. A second run gets every close a day later. With 200 companies over 15 years, that puts one company in five in another tenth. The same snapshot always gives the same files. The market is made up, so the numbers say nothing about real ones. It takes about a minute.

## Real data

```bash
cp .env.example .env   # then fill in SEC_USER_AGENT
uv run pitstore ingest sec --tickers AAPL,MSFT,JNJ --root ./store
uv run pitstore ingest boc --root ./store
uv run pitstore build --root ./store
```

[Ingestion](ingestion.md) explains what each source gives, how sure its dates are and what the options mean. What a source left out goes to standard error.

- **Settings:** `ingest sec` needs `SEC_USER_AGENT` and `ingest tiingo` needs `TIINGO_API_KEY`. They come from the environment, or from a file `.env` in the current folder. Only these two names are read from the file, a variable that is already set wins, and the values are never printed or stored.
- **Without `--tickers`**, `sec` and `tiingo` read every company in the list, and those become members of `us_large`. See the warning below.
- **`--tickers`, `--start` and `--end` are stored with the ingest.** `--universe` and `--cache` aren't, because they're paths of your machine. The list of companies itself is kept in `raw/`.

## Quality report

`qa` verifies the files of a snapshot first and stops if one is damaged. Then it reports:

- **Each field:** its rows, its entities, the first and last day its rows start on, and its corrections. A correction is a row that changes an earlier one about the same first day. That includes withdrawals, and the news that somebody left a universe. The same value downloaded twice isn't one.
- **Corporate actions:** splits and dividends, each counted once.
- **Sessions without a close:** trading days in New York between an entity's first and last close for which it has none. All prices are taken to be from New York.
- **Rows that break a known-at rule:** rows known before their source's [rule](architecture.md) allows, such as a close known before 18:00 or a year's income known before the year was over. If there are any, `qa` names them and exits with 1. Adding such a row is already refused, so this is a second look with separate code.

Long lists stop after 20 lines and say how many are left. `pitstore.qa.check` gives all of them in Python.

**`us_large` has survivorship bias.** It's a list of companies that are large today, and it counts them as members since 2000. Companies that failed, shrank or were bought are missing. `qa` prints a warning for every snapshot that has such a list, also one given with `--universe`, and it isn't an error. Don't use `us_large` to judge whether a strategy would have worked. `synth_all` has no such bias.

## In scripts

Results go to standard output and messages to standard error, so this works:

```bash
id=$(uv run pitstore build --root ./store)
uv run pitstore snapshot verify --root ./store --id "$id"
```

| Exit code | Meaning |
|---|---|
| 0 | Fine |
| 1 | A check failed, a file is damaged or can't be read, a download didn't work, or Python runs [under Rosetta](#under-rosetta) |
| 2 | Wrong usage: an unknown option, a value that isn't allowed, a missing setting, or a snapshot that isn't there |

## Under Rosetta

On a Mac with Apple silicon, a Python built for Intel runs under Rosetta. Polars isn't safe there: parts of a finished table can turn into zeros or nulls while the program still uses it. The program then crashes, or it gives a wrong answer without an error. pitstore can't prevent that, so it stops at `import pitstore` with a message and exit code 1. That goes for the command, scripts and notebooks.

uv picks such a Python if one is installed and is newer than the native one. In a clone of pitstore, make the environment again:

```bash
uv venv --clear --python cpython-3.12-macos-aarch64-none
uv sync --frozen
```

Check with `uv run python -c "import platform; print(platform.machine())"`, which should print `arm64`. A Mac with an Intel processor has no Rosetta, and pitstore starts there, but it isn't tested on one.

**Containers.** On a Mac with Apple silicon, use a Linux image for ARM (`linux/arm64`). Docker Desktop can run an Intel image (`linux/amd64`) too, also under Rosetta, and pitstore starts in it. The fault hasn't been seen there: a test that makes and rereads Polars tables found all 595,200 tables unharmed in 36 container runs, while the same test on an Intel Python directly on macOS failed all 12 times. macOS was reclaiming memory during every run, and Linux too in half of them. That was Polars alone, on one Mac, and it doesn't prove that it can't happen.
