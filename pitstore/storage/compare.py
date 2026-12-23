"""What one snapshot has that another doesn't."""

from collections.abc import Collection, Iterable
from dataclasses import dataclass

import polars as pl
import pyarrow as pa
import pyarrow.compute as pc

from pitstore.interfaces import Storage
from pitstore.layout import parse_data_path
from pitstore.manifest import FileEntry
from pitstore.model import Group

_VALUE = ["entity_id", "field", "valid_from"]
"""What a value is about. Rows that share it are versions of one value."""


@dataclass(frozen=True)
class FieldDiff:
    """Rows of one field."""

    dataset: str
    group: str
    field: str
    added: int
    removed: int
    corrections: int
    """Added rows for a value that `a` has, with another value or end than the newest there."""


@dataclass(frozen=True)
class SnapshotDiff:
    """The way from snapshot `a` to snapshot `b`."""

    a: str
    b: str
    added: tuple[FileEntry, ...]
    removed: tuple[FileEntry, ...]
    fields: tuple[FieldDiff, ...]
    """Only fields with rows that were added or removed."""

    def lines(self) -> list[str]:
        """The difference as text."""
        head = [f"from {self.a}", f"to   {self.b}", ""]
        if not self.added and not self.removed:
            return [*head, "no differences"]
        return [
            *head,
            f"{len(self.added)} files added, {len(self.removed)} removed",
            *(f"+ {entry.path}" for entry in self.added),
            *(f"- {entry.path}" for entry in self.removed),
            "",
            *_table(self.fields),
        ]


def diff(storage: Storage, a: str, b: str) -> SnapshotDiff:
    """Compare two snapshots, usually an older one with a newer one.

    Reads the rows of the files that only one of them has and, to find corrections, the
    groups of `a` that got new rows. It doesn't check the files, `Storage.verify` does.
    """
    a, b = storage.resolve(a), storage.resolve(b)
    old, new = set(storage.manifest(a).files), set(storage.manifest(b).files)
    added, removed = sorted(new - old), sorted(old - new)
    came, went = _ingests_by_group(added), _ingests_by_group(removed)
    fields = []
    for group in sorted(came.keys() | went.keys()):
        more = _rows(storage, b, group, came.get(group, ()))
        fewer = _rows(storage, a, group, went.get(group, ()))
        fixed = _corrections(_rows(storage, a, group), more) if more.height else more
        counts = [dict(rows["field"].value_counts().iter_rows()) for rows in (more, fewer, fixed)]
        for field in sorted(counts[0].keys() | counts[1].keys()):
            fields.append(FieldDiff(*group, field, *(count.get(field, 0) for count in counts)))
    return SnapshotDiff(a, b, tuple(added), tuple(removed), tuple(fields))


def _ingests_by_group(files: Iterable[FileEntry]) -> dict[Group, set[str]]:
    found: dict[Group, set[str]] = {}
    for entry in files:
        if entry.path.startswith("data/"):
            parts = parse_data_path(entry.path)
            found.setdefault(Group(parts.dataset, parts.group), set()).add(parts.ingest_id)
    return found


def _rows(
    storage: Storage, snapshot: str, group: Group, ingests: Collection[str] | None = None
) -> pl.DataFrame:
    """The rows of a group, or only those that came with some ingests."""
    chosen = (
        None
        if ingests is None
        else pc.field("ingest_id").isin(pa.array(sorted(ingests), pa.string()))
    )
    columns = [*_VALUE, "value", "valid_to", "known_at", "ingest_id"]
    table = storage.dataset(snapshot, *group).to_table(columns=columns, filter=chosen)
    return pl.DataFrame(table)


def _corrections(old: pl.DataFrame, more: pl.DataFrame) -> pl.DataFrame:
    """The rows in `more` that say something else than the newest version in `old`."""
    newest = old.sort("known_at", "ingest_id").unique(_VALUE, keep="last", maintain_order=True)
    pairs = more.join(newest, on=_VALUE, suffix="_old")
    return pairs.filter(
        pl.col("value").ne_missing(pl.col("value_old"))
        | pl.col("valid_to").ne_missing(pl.col("valid_to_old"))
    )


def _table(fields: Iterable[FieldDiff]) -> list[str]:
    rows: list[tuple[str, ...]] = [("dataset", "field", "added", "removed", "corrections")]
    for f in fields:
        counts = (f"{count:,}" for count in (f.added, f.removed, f.corrections))
        rows.append((f"{f.dataset}/{f.group}", f.field, *counts))
    wide = [max(len(row[place]) for row in rows) for place in range(5)]
    return [
        "  ".join(
            cell.ljust(width) if place < 2 else cell.rjust(width)
            for place, (cell, width) in enumerate(zip(row, wide, strict=True))
        )
        for row in rows
    ]
