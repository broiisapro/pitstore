"""Every protocol, used once from a source to a feature before others build on them."""

import hashlib
from collections.abc import Iterable, Mapping, Sequence
from datetime import datetime

import polars as pl
import pyarrow as pa
import pyarrow.compute as pc
import pyarrow.dataset as ds
import pytest

from pitstore import layout
from pitstore.errors import SnapshotNotFound
from pitstore.interfaces import AsOfView, Source, Storage
from pitstore.manifest import FileEntry, Manifest
from pitstore.model import SCHEMA, SOURCE_SCHEMA, validate
from pitstore.parquet import read_table, rows_digest, write_table
from pitstore.registry import Registry
from pitstore.testing import MemoryView
from tests.core.test_testing import Q1, Q2, at, row


class ListSource:
    """Two reports, and a correction of the first."""

    name = "synthetic"

    def fetch(self) -> Iterable[pa.RecordBatch]:
        rows = [row(Q1, at(5, 1), 1.0), row(Q2, at(8, 1), 2.0), row(Q2, at(9, 1), 2.5)]
        yield from pa.Table.from_pylist(rows, SCHEMA).select(SOURCE_SCHEMA.names).to_batches()

    def raw(self) -> Mapping[str, bytes]:
        return {"reports.json": b"[]"}


class DictStorage:
    """A store in a dictionary: enough to try the interface, not to keep data."""

    def __init__(self) -> None:
        self.files: dict[str, bytes] = {}

    def append(
        self,
        source: str,
        rows: pa.Table,
        raw: Mapping[str, bytes] | None = None,
        settings: Mapping[str, str] | None = None,
    ) -> str:
        validate(rows, schema=SOURCE_SCHEMA)
        number = 1 + sum(path.startswith("ingests/") for path in self.files)
        ingest_id = layout.make_ingest_id(number, source, rows_digest(rows))
        stored = rows.append_column("ingest_id", pa.array([ingest_id] * len(rows), pa.string()))
        for group, year, part in layout.partitions(stored):
            self.files[layout.data_path(*group, year, ingest_id)] = write_table(part)
        for name, content in (raw or {}).items():
            self.files[layout.raw_path(ingest_id, name)] = content
        self.files[layout.ingest_path(ingest_id)] = b"{}"
        return ingest_id

    def build(self) -> str:
        entries = []
        for path, content in self.files.items():
            if path.startswith(("data/", "ingests/")):
                rows = read_table(content).num_rows if path.startswith("data/") else 0
                entries.append(FileEntry(path, hashlib.sha256(content).hexdigest(), rows))
        manifest = Manifest(entries)
        self.files[layout.snapshot_path(manifest.snapshot_id)] = manifest.to_bytes()
        self.files[layout.LATEST] = manifest.snapshot_id.encode()
        return manifest.snapshot_id

    def snapshots(self) -> list[str]:
        return sorted(path[10:-5] for path in self.files if path.startswith("snapshots/"))

    def resolve(self, snapshot: str | None) -> str:
        if snapshot is None:
            return self.files[layout.LATEST].decode()
        for known in self.snapshots():
            if known.startswith(snapshot):
                return known
        raise SnapshotNotFound(snapshot)

    def manifest(self, snapshot: str) -> Manifest:
        return Manifest.from_bytes(self.files[layout.snapshot_path(snapshot)])

    def verify(self, snapshot: str) -> list[str]:
        return [
            entry.path
            for entry in self.manifest(snapshot).files
            if hashlib.sha256(self.files[entry.path]).hexdigest() != entry.sha256
        ]

    def dataset(self, snapshot: str, dataset: str, group: str) -> ds.Dataset:
        start = f"data/{dataset}/{group}/"
        paths = [e.path for e in self.manifest(snapshot).files if e.path.startswith(start)]
        tables = [read_table(self.files[path]) for path in paths]
        return ds.dataset(pa.concat_tables(tables) if tables else SCHEMA.empty_table())


def open_view(storage: Storage, asof: datetime, snapshot: str | None = None) -> AsOfView:
    snapshot_id = storage.resolve(snapshot)
    rows = storage.dataset(snapshot_id, "facts", "fundamental").to_table()
    return MemoryView(rows, asof, snapshot_id)


def test_from_a_source_to_a_feature() -> None:
    source: Source = ListSource()
    storage: Storage = DictStorage()
    storage.append(source.name, pa.Table.from_batches(source.fetch()), source.raw(), {"seed": "7"})
    snapshot = storage.build()
    assert storage.snapshots() == [snapshot]
    assert storage.verify(snapshot) == []
    assert sum(entry.rows for entry in storage.manifest(snapshot).files) == 3

    features = Registry()

    @features.feature(name="equity_growth", inputs=("book_equity",))
    def equity_growth(view: AsOfView, entities: Sequence[str]) -> pl.DataFrame:
        return (
            view.history(entities, ["book_equity"], Q1, Q2)
            .group_by("entity_id")
            .agg((pl.col("value").last() / pl.col("value").first() - 1).alias("value"))
        )

    before = equity_growth(open_view(storage, at(8, 15), snapshot[:8]), ["AAA"])
    after = equity_growth(open_view(storage, at(9, 15)), ["AAA"])
    assert before.rows() == [("AAA", 1.0)]
    assert after.rows() == [("AAA", 1.5)]


def test_a_later_ingest_does_not_change_an_older_snapshot() -> None:
    storage: Storage = DictStorage()
    rows = pa.Table.from_batches(ListSource().fetch())
    storage.append("synthetic", rows.slice(0, 1))
    first = storage.build()
    storage.append("synthetic", rows.slice(1))
    second = storage.build()
    assert first != second
    assert storage.resolve(None) == second
    old = storage.dataset(first, "facts", "fundamental").to_table()
    assert pc.max(old["value"]).as_py() == 1.0
    with pytest.raises(SnapshotNotFound):
        storage.resolve("f" * 8)
