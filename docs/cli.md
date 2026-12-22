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
| `build` | Makes a [snapshot](storage.md#snapshots) of everything ingested so far | Its id and nothing else |
| `snapshot list` | Lists the snapshots in alphabetical order | One id per line, with `newest` after the last one built |
| `snapshot show` | Shows what a snapshot holds | A line with the totals, then the SHA-256, rows and path of every file |
| `snapshot verify` | Reads every file and compares its SHA-256 | `verified`, or one line per problem |
| `qa` | Checks every row of a snapshot | The [report](#quality-report) |

Every command needs `--root`, the folder of the store. `ingest` makes the folder if it isn't there. `show` and `verify` take `--id` with a snapshot id or its first 8 or more characters, and use the newest snapshot without it. `qa` calls the same option `--snapshot`.

Ingesting the same rows again changes nothing and prints the first id.

## Quality report

`qa` verifies the files of a snapshot first and stops if one is damaged. Then it reports:

- **Each field:** its rows, its entities, the first and last day its rows start on, and its corrections. A correction is a row that changes an earlier one about the same first day. That includes withdrawals, and the news that somebody left a universe. The same value downloaded twice isn't one.
- **Corporate actions:** splits and dividends, each counted once.
- **Sessions without a close:** trading days in New York between an entity's first and last close for which it has none. All prices are taken to be from New York.
- **Rows that break a known-at rule:** rows known before their source's [rule](architecture.md) allows, such as a close known before 18:00 or a year's income known before the year was over. If there are any, `qa` names them and exits with 1. Adding such a row is already refused, so this is a second look with separate code.

Long lists stop after 20 lines and say how many are left. `pitstore.qa.check` gives all of them in Python.

**`us_large` has survivorship bias.** It's a list of companies that are large today, and it counts them as members since 2000. Companies that failed, shrank or were bought are missing. `qa` prints this warning for every snapshot that has the list, and it isn't an error. Don't use `us_large` to judge whether a strategy would have worked. `synth_all` has no such bias.

## In scripts

Results go to standard output and messages to standard error, so this works:

```bash
id=$(uv run pitstore build --root ./store)
uv run pitstore snapshot verify --root ./store --id "$id"
```

| Exit code | Meaning |
|---|---|
| 0 | Fine |
| 1 | A check failed, or a file is damaged or can't be read |
| 2 | Wrong usage: an unknown option, a value that isn't allowed, or a snapshot that isn't there |
