"""The `pitstore` command. It reads options and calls the function that does the work.

Results go to standard output and everything else to standard error, so a script can use
what a command prints. Exit codes: 0 is fine, 1 means a check failed or the store can't be
read, 2 means the command was used wrongly.
"""

import os
from collections.abc import Iterator
from datetime import datetime
from pathlib import Path
from typing import Annotated, Any

import duckdb
import pyarrow as pa
import typer
from typer.core import TyperGroup

from pitstore import bench, qa, repro, synthetic
from pitstore.errors import (
    AmbiguousSnapshot,
    NaiveTime,
    PitstoreError,
    SnapshotNotFound,
    UnknownField,
)
from pitstore.features.materialize import materialize as store_features
from pitstore.ingest import InvalidOption, open_source
from pitstore.ingest.sec import MissingUserAgent
from pitstore.ingest.tiingo import MissingKey
from pitstore.interfaces import Source
from pitstore.model import SOURCE_SCHEMA
from pitstore.policies import to_utc
from pitstore.query.lineage import lineage as find_lineage
from pitstore.repro import FolderInUse, InvalidQuery, Query, UnknownFormat, to_csv, to_file
from pitstore.service import DEFAULT_PORT
from pitstore.service import serve as run_server
from pitstore.storage import Store, diff, open_storage
from pitstore.store import PitStore

_WRONG_USAGE = (
    AmbiguousSnapshot,
    FolderInUse,
    InvalidOption,
    InvalidQuery,
    MissingKey,
    MissingUserAgent,
    NaiveTime,
    SnapshotNotFound,
    UnknownField,
    UnknownFormat,
)
_FROM_ENV_FILE = ("SEC_USER_AGENT", "TIINGO_API_KEY")
_KEPT_SETTINGS = ("tickers", "start", "end")
"""Options that go into the store. The others are paths of this machine."""


class _Commands(TyperGroup):
    """Turns errors that are raised on purpose into one line and an exit code."""

    def invoke(self, ctx: Any) -> Any:
        try:
            return super().invoke(ctx)
        except BrokenPipeError:  # `| head` has seen enough, which Typer handles
            raise
        except (PitstoreError, OSError) as error:
            typer.echo(f"error: {error}", err=True)
            raise typer.Exit(2 if isinstance(error, _WRONG_USAGE) else 1) from error
        except (
            duckdb.Error,
            pa.ArrowException,
        ) as error:  # queries open files without hashing them first
            typer.echo(f"error: {error}\n`pitstore snapshot verify` names damaged files", err=True)
            raise typer.Exit(1) from error


app = typer.Typer(
    name="pitstore",
    cls=_Commands,
    help="A point-in-time data store for quant research.",
    no_args_is_help=True,
    add_completion=False,
    rich_markup_mode=None,
    pretty_exceptions_enable=False,
)
ingest = typer.Typer(help="Add rows to a store.", no_args_is_help=True)
snapshot = typer.Typer(help="List, show, verify and compare snapshots.", no_args_is_help=True)
app.add_typer(ingest, name="ingest")
app.add_typer(snapshot, name="snapshot")

Root = Annotated[str, typer.Option(help="The folder of the store, or s3://bucket/prefix.")]
Config = Annotated[
    Path | None,
    typer.Option(
        exists=True, dir_okay=False, help="Settings for a store on S3, such as configs/s3.yaml."
    ),
]
_SNAPSHOT_HELP = "A snapshot id or its first 8 or more characters.  [default: newest]"
SnapshotId = Annotated[str | None, typer.Option("--id", help=_SNAPSHOT_HELP)]
Snapshot = Annotated[str | None, typer.Option("--snapshot", help=_SNAPSHOT_HELP)]


def _open(root: str, config: Path | None = None) -> Store:
    try:
        return open_storage(root, config)
    except ValueError as error:
        hint = "--root" if config is None else "--root or --config"
        raise typer.BadParameter(str(error), param_hint=hint) from error


@ingest.command("synthetic")
def ingest_synthetic(
    root: Root,
    seed: Annotated[int, typer.Option(help="Another seed gives another market.")] = 7,
    entities: Annotated[int, typer.Option(help="How many companies.")] = 200,
    years: Annotated[int, typer.Option(help="How many years, up to the end of 2019.")] = 15,
    config: Config = None,
) -> None:
    """Add made-up market data and print the id of the ingest."""
    storage = _open(root, config)
    try:
        rows = synthetic.generate(seed, entities, years)
    except ValueError as error:
        raise typer.BadParameter(str(error)) from error
    settings = {"seed": str(seed), "entities": str(entities), "years": str(years)}
    typer.echo(storage.append("synthetic", rows, settings=settings))


Tickers = Annotated[
    str | None,
    typer.Option(help="Such as AAPL,MSFT.  [default: every company in the list]"),
]
Universe = Annotated[
    str | None,
    typer.Option(help="A list of companies to use instead of configs/universe_us_large.yaml."),
]
Start = Annotated[str | None, typer.Option(help="The first day, such as 2024-03-04.")]
End = Annotated[str | None, typer.Option(help="The last day, such as 2024-04-05.")]


@ingest.command("sec")
def ingest_sec(
    root: Root, tickers: Tickers = None, universe: Universe = None, config: Config = None
) -> None:
    """Add figures from company reports. Needs SEC_USER_AGENT."""
    _ingest(root, config, "sec", tickers=tickers, universe=universe)


@ingest.command("boc")
def ingest_boc(root: Root, start: Start = None, end: End = None, config: Config = None) -> None:
    """Add the Bank of Canada's rates for US dollars."""
    _ingest(root, config, "boc", start=start, end=end)


@ingest.command("tiingo")
def ingest_tiingo(
    root: Root,
    tickers: Tickers = None,
    universe: Universe = None,
    start: Start = None,
    end: End = None,
    cache: Annotated[str | None, typer.Option(help="The folder for Tiingo's answers.")] = None,
    config: Config = None,
) -> None:
    """Add prices, splits and dividends. Needs TIINGO_API_KEY."""
    _ingest(
        root,
        config,
        "tiingo",
        tickers=tickers,
        universe=universe,
        start=start,
        end=end,
        cache=cache,
    )


def _ingest(root: str, config: Path | None, name: str, **options: str | None) -> None:
    storage = _open(root, config)
    _read_env_file(Path(".env"))
    given = {option: value for option, value in options.items() if value is not None}
    source = open_source(name, **given)
    rows = pa.Table.from_batches(source.fetch(), SOURCE_SCHEMA)
    settings = {option: given[option] for option in _KEPT_SETTINGS if option in given}
    ingest_id = storage.append(source.name, rows, source.raw(), settings)
    for line in _left_out(source):
        typer.echo(f"left out: {line}", err=True)
    typer.echo(ingest_id)


def _left_out(source: Source) -> Iterator[str]:
    """What a source says it skipped. Not every source counts the same things."""
    for reason, count in getattr(source, "skipped", {}).items():
        yield f"{reason} ({count})"
    if days := getattr(source, "days_without_rate", ()):
        yield f"days without a rate ({len(days)})"


def _read_env_file(path: Path) -> None:
    """Take the settings of the sources from a `.env` file. Variables that are set win."""
    if not path.is_file():
        return
    for line in path.read_text(encoding="utf-8-sig", errors="replace").splitlines():
        name, _, value = line.strip().removeprefix("export ").partition("=")
        name, value = name.strip(), value.strip()
        if value[:1] in {"'", '"'}:
            value = value[1:].partition(value[0])[0]
        else:
            value = value.partition(" #")[0].strip()
        if name in _FROM_ENV_FILE and value:
            os.environ.setdefault(name, value)


@app.command()
def build(root: Root, config: Config = None) -> None:
    """Make a snapshot of everything ingested so far and print its id, and nothing else."""
    typer.echo(_open(root, config).build())


@snapshot.command("list")
def snapshot_list(root: Root, config: Config = None) -> None:
    """Print the id of every snapshot, in alphabetical order."""
    storage = _open(root, config)
    known = storage.snapshots()
    if not known:
        typer.echo("there are no snapshots yet", err=True)
        return
    try:
        newest = storage.resolve(None)
    except SnapshotNotFound:  # a build that was cut off before it got to LATEST
        newest = None
    for name in known:
        typer.echo(f"{name}  newest" if name == newest else name)


@snapshot.command("show")
def snapshot_show(root: Root, chosen: SnapshotId = None, config: Config = None) -> None:
    """Print every file of a snapshot with its SHA-256 and its number of rows."""
    storage = _open(root, config)
    manifest = storage.manifest(storage.resolve(chosen))
    rows = sum(entry.rows for entry in manifest.files)
    typer.echo(f"{manifest.snapshot_id}: {len(manifest.files)} files, {rows} rows")
    for entry in manifest.files:
        typer.echo(f"{entry.sha256}  {entry.rows:>9}  {entry.path}")


@snapshot.command("verify")
def snapshot_verify(root: Root, chosen: SnapshotId = None, config: Config = None) -> None:
    """Read every file of a snapshot. Prints `verified`, or what's wrong and exits with 1."""
    storage = _open(root, config)
    problems = storage.verify(storage.resolve(chosen))
    for problem in problems:
        typer.echo(problem)
    if problems:
        raise typer.Exit(1)
    typer.echo("verified")


@snapshot.command("diff")
def snapshot_diff(
    root: Root,
    old: Annotated[str, typer.Argument(help="A snapshot id or its first 8 or more characters.")],
    new: Annotated[str | None, typer.Argument(help="Another one.  [default: newest]")] = None,
    config: Config = None,
) -> None:
    """Print which files and rows one snapshot has and another hasn't."""
    storage = _open(root, config)
    for line in diff(storage, old, storage.resolve(new)).lines():
        typer.echo(line)


@app.command("qa")
def quality(root: Root, chosen: Snapshot = None, config: Config = None) -> None:
    """Report what a snapshot holds. Exits with 1 if a row was known too early."""
    storage = _open(root, config)
    report = qa.check(storage, storage.resolve(chosen))
    for line in report.lines():
        typer.echo(line)
    if not report.ok:
        raise typer.Exit(1)


@app.command()
def query(
    root: Root,
    fields: Annotated[str, typer.Option(help="Stored fields and features: close_adj,ret_21d.")],
    asof: Annotated[str, typer.Option(help="The moment, such as 2018-06-29T22:00:00Z.")],
    universe: Annotated[str | None, typer.Option(help="Ask about its members at that moment.")] = (
        None
    ),
    entities: Annotated[str | None, typer.Option(help="Or name them: SYN000001,SYN000002.")] = None,
    lookback: Annotated[
        int | None, typer.Option(min=0, help="Leave out values older than this many days.")
    ] = None,
    chosen: Snapshot = None,
    out: Annotated[
        str | None, typer.Option(help="A .parquet or .csv file.  [default: print as CSV]")
    ] = None,
    config: Config = None,
) -> None:
    """Answer a question with what was known at a moment."""
    if (universe is None) == (entities is None):
        raise typer.BadParameter("name either --universe or --entities")
    moment = _moment(asof)
    _open(root, config)
    store = PitStore(root, config=config)
    snapshot_id = store.resolve(chosen)
    result = store.features(
        fields=_names(fields, "--fields"),
        asof=moment,
        universe=universe,
        entities=None if entities is None else _names(entities, "--entities"),
        snapshot=snapshot_id,
        lookback=lookback,
    )
    if out is None:
        typer.echo(to_csv(result), nl=False)
    else:
        Path(out).write_bytes(to_file(result, out))
    typer.echo(f"{result.height} rows from snapshot {snapshot_id}", err=True)


@app.command("materialize")
def materialize(
    root: Root,
    fields: Annotated[str, typer.Option(help="Features to store: ret_21d,vol_63d.")],
    asof: Annotated[str, typer.Option(help="One or more moments, such as 2018-06-29T22:00:00Z.")],
    chosen: Snapshot = None,
    config: Config = None,
) -> None:
    """Store features for every entity, so that queries don't calculate them again."""
    storage = _open(root, config)
    moments = [_moment(text) for text in _names(asof, "--asof")]
    typer.echo(store_features(storage, _names(fields, "--fields"), moments, snapshot=chosen))


@app.command("bench")
def benchmark(root: Root, config: Config = None) -> None:
    """Time typical questions on a store with synthetic data. Takes a minute or less."""
    _open(root, config)
    try:
        rows = bench.run(root, config=config)
    except ValueError as error:
        raise typer.BadParameter(str(error), param_hint="--root") from error
    typer.echo(bench.as_markdown(rows))


Question = Annotated[
    Path, typer.Option("--query", exists=True, dir_okay=False, help="A question in a YAML file.")
]


@app.command("lineage")
def lineage(root: Root, question: Question, chosen: Snapshot = None, config: Config = None) -> None:
    """Print the raw files and features an answer depends on."""
    storage = _open(root, config)
    for line in find_lineage(storage, chosen, Query.load(question)).lines():
        typer.echo(line)


@app.command("repro")
def reproduce(
    root: Root,
    snapshot_id: Annotated[
        str, typer.Option("--snapshot", help="A snapshot id or its first 8 or more characters.")
    ],
    question: Question,
    out: Annotated[Path, typer.Option(help="The folder for the result.")],
    config: Config = None,
) -> None:
    """Answer a question from a file. The same snapshot always gives the same files."""
    _open(root, config)
    repro.save(repro.run(root, snapshot_id, Query.load(question), config=config), out)


@app.command("serve")
def serve(
    root: Root,
    port: Annotated[int, typer.Option(min=1, max=65_535)] = DEFAULT_PORT,
    config: Config = None,
) -> None:
    """Answer questions over HTTP, for programs on this computer only."""
    _open(root, config).resolve(None)

    def say(address: str) -> None:
        typer.echo(f"serving on {address} until you press Ctrl-C", err=True)

    run_server(root, port=port, config=config, when_ready=say)


def _moment(text: str) -> datetime:
    try:
        return to_utc(text)
    except NaiveTime:
        raise
    except ValueError as error:
        raise typer.BadParameter(str(error), param_hint="--asof") from error


def _names(text: str, option: str) -> list[str]:
    names = [name.strip() for name in text.split(",") if name.strip()]
    if not names:
        raise typer.BadParameter("name at least one", param_hint=option)
    return names
