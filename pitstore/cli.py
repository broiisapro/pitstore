"""The `pitstore` command. It reads options and calls the function that does the work.

Results go to standard output and everything else to standard error, so a script can use
what a command prints. Exit codes: 0 is fine, 1 means a check failed or the store can't be
read, 2 means the command was used wrongly.
"""

from typing import Annotated, Any

import typer
from typer.core import TyperGroup

from pitstore import qa, synthetic
from pitstore.errors import (
    AmbiguousSnapshot,
    NaiveTime,
    PitstoreError,
    SnapshotNotFound,
    UnknownField,
)
from pitstore.storage import Store, open_storage

_WRONG_USAGE = (AmbiguousSnapshot, NaiveTime, SnapshotNotFound, UnknownField)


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
snapshot = typer.Typer(help="List, show and verify snapshots.", no_args_is_help=True)
app.add_typer(ingest, name="ingest")
app.add_typer(snapshot, name="snapshot")

Root = Annotated[str, typer.Option(help="The folder of the store.")]
_SNAPSHOT_HELP = "A snapshot id or its first 8 or more characters.  [default: newest]"
SnapshotId = Annotated[str | None, typer.Option("--id", help=_SNAPSHOT_HELP)]
Snapshot = Annotated[str | None, typer.Option("--snapshot", help=_SNAPSHOT_HELP)]


def _open(root: str) -> Store:
    try:
        return open_storage(root)
    except ValueError as error:
        raise typer.BadParameter(str(error), param_hint="--root") from error


@ingest.command("synthetic")
def ingest_synthetic(
    root: Root,
    seed: Annotated[int, typer.Option(help="Another seed gives another market.")] = 7,
    entities: Annotated[int, typer.Option(help="How many companies.")] = 200,
    years: Annotated[int, typer.Option(help="How many years, up to the end of 2019.")] = 15,
) -> None:
    """Add made-up market data and print the id of the ingest."""
    storage = _open(root)
    try:
        rows = synthetic.generate(seed, entities, years)
    except ValueError as error:
        raise typer.BadParameter(str(error)) from error
    settings = {"seed": str(seed), "entities": str(entities), "years": str(years)}
    typer.echo(storage.append("synthetic", rows, settings=settings))


@app.command()
def build(root: Root) -> None:
    """Make a snapshot of everything ingested so far and print its id, and nothing else."""
    typer.echo(_open(root).build())


@snapshot.command("list")
def snapshot_list(root: Root) -> None:
    """Print the id of every snapshot, in alphabetical order."""
    storage = _open(root)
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
def snapshot_show(root: Root, chosen: SnapshotId = None) -> None:
    """Print every file of a snapshot with its SHA-256 and its number of rows."""
    storage = _open(root)
    manifest = storage.manifest(storage.resolve(chosen))
    rows = sum(entry.rows for entry in manifest.files)
    typer.echo(f"{manifest.snapshot_id}: {len(manifest.files)} files, {rows} rows")
    for entry in manifest.files:
        typer.echo(f"{entry.sha256}  {entry.rows:>9}  {entry.path}")


@snapshot.command("verify")
def snapshot_verify(root: Root, chosen: SnapshotId = None) -> None:
    """Read every file of a snapshot. Prints `verified`, or what's wrong and exits with 1."""
    storage = _open(root)
    problems = storage.verify(storage.resolve(chosen))
    for problem in problems:
        typer.echo(problem)
    if problems:
        raise typer.Exit(1)
    typer.echo("verified")


@app.command("qa")
def quality(root: Root, chosen: Snapshot = None) -> None:
    """Report what a snapshot holds. Exits with 1 if a row was known too early."""
    storage = _open(root)
    report = qa.check(storage, storage.resolve(chosen))
    for line in report.lines():
        typer.echo(line)
    if not report.ok:
        raise typer.Exit(1)
