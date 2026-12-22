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
| `query` | Answers a [question](#questions) with what was known at a moment | The answer as CSV, unless `--out` names a file |
| `qa` | Checks every row of a snapshot | The [report](#quality-report) |

Every command needs `--root`, the folder of the store. `ingest` makes the folder if it isn't there. `show` and `verify` take `--id` with a snapshot id or its first 8 or more characters, and use the newest snapshot without it. `query` and `qa` call the same option `--snapshot`.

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
| 1 | A check failed, a file is damaged or can't be read, or a download didn't work |
| 2 | Wrong usage: an unknown option, a value that isn't allowed, a missing setting, or a snapshot that isn't there |
