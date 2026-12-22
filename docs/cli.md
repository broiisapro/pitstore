# Command line

`pitstore` runs the parts of the store from a terminal. Start it with `uv run pitstore`, or `python -m pitstore`. `--help` works after every command.

```bash
uv run pitstore ingest synthetic --seed 7 --entities 200 --years 15 --root ./store
uv run pitstore build --root ./store
uv run pitstore snapshot verify --root ./store
```

The last line prints `verified`.

| Command | What it does | What it prints |
|---|---|---|
| `ingest synthetic` | Adds [made-up market data](synthetic.md). `--seed`, `--entities` and `--years` are 7, 200 and 15 unless you say otherwise | The id of the ingest |
| `build` | Makes a [snapshot](storage.md#snapshots) of everything ingested so far | Its id and nothing else |
| `snapshot list` | Lists the snapshots in alphabetical order | One id per line, with `newest` after the last one built |
| `snapshot show` | Shows what a snapshot holds | A line with the totals, then the SHA-256, rows and path of every file |
| `snapshot verify` | Reads every file and compares its SHA-256 | `verified`, or one line per problem |

Every command needs `--root`, the folder of the store. `ingest` makes the folder if it isn't there. `show` and `verify` take `--id` with a snapshot id or its first 8 or more characters, and use the newest snapshot without it.

Ingesting the same rows again changes nothing and prints the first id.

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
