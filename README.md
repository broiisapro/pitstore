# pitstore

A point-in-time data store for quant research. Every row carries two clocks: the period it describes and the moment it became known. A question asked "as of" a moment in the past is answered only with what was known then, so a backtest can't see the future by accident.

**Status:** early. Appending rows to a store, the newest values as of a moment and adjusted prices each work on their own. Snapshots, which connect them, are next, then the ten features and the command line. The [parts list](docs/architecture.md#parts) says what's built.

- [Architecture](docs/architecture.md): the two clocks, the as-of rule, adjusted prices and the file format
- [Storage](docs/storage.md), [queries](docs/queries.md), [sessions and adjusted prices](docs/features.md), [ingestion](docs/ingestion.md)
- [Synthetic data](docs/synthetic.md): seeded market data full of traps

## Install

You need [uv](https://docs.astral.sh/uv/) 0.13.1 or newer. It fetches Python 3.12 by itself.

```bash
git clone https://github.com/broiisapro/pitstore.git
cd pitstore
uv sync --frozen
```

Tests need no network and no keys. `.env.example` lists the settings that real data sources will use.

## Checks

```bash
uv sync --frozen
uv run ruff check . && uv run ruff format --check .
uv run mypy pitstore
uv run pytest -q
```

CI runs the same four on every pull request, with the tests on Linux x64, Linux ARM and macOS ARM.

`scripts/check_phase1.sh` clones the project into a temporary folder and runs everything the first release promises. It still reports failures, because some of those commands don't exist yet.

## Licence

MIT. See [LICENSE](LICENSE).
