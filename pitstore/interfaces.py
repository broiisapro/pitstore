"""What the parts of the store expect of each other.

A feature never sees the store. It gets an `AsOfView`, which has already dropped everything
that wasn't known yet, so there is one small place where the future could leak in.
"""

from collections.abc import Iterable, Mapping, Sequence
from datetime import date, datetime
from typing import Protocol

import polars as pl
import pyarrow as pa
import pyarrow.dataset as ds

from pitstore.errors import NotAList
from pitstore.manifest import Manifest

VIEW_COLUMNS: Mapping[str, pl.DataType] = {
    "entity_id": pl.String(),
    "field": pl.String(),
    "value": pl.Float64(),
    "valid_from": pl.Date(),
    "valid_to": pl.Date(),
    "known_at": pl.Datetime("us", "UTC"),
}
"""Columns of `AsOfView.latest` and `AsOfView.history`."""

ACTION_COLUMNS: Mapping[str, pl.DataType] = {
    "entity_id": pl.String(),
    "kind": pl.String(),
    "value": pl.Float64(),
    "ex_date": pl.Date(),
    "known_at": pl.Datetime("us", "UTC"),
}
"""Columns of `AsOfView.actions`."""


def as_names(names: Iterable[str]) -> list[str]:
    """The different names, sorted. A single string is refused."""
    if isinstance(names, str):
        raise NotAList(f"{names!r} is one string; put it in a list")
    return sorted(set(names))


class Storage(Protocol):
    """Keeps rows for good and names what it held with a snapshot id."""

    def append(
        self,
        source: str,
        rows: pa.Table,
        raw: Mapping[str, bytes] = ...,
        settings: Mapping[str, str] = ...,
    ) -> str:
        """Add rows in `SOURCE_SCHEMA` and return their `ingest_id`.

        The same rows from the same source again change nothing and return the first id.
        """
        ...

    def build(self) -> str:
        """Make a snapshot of everything ingested so far and return its id."""
        ...

    def snapshots(self) -> list[str]:
        """The ids of all snapshots."""
        ...

    def resolve(self, snapshot: str | None) -> str:
        """The full id for a prefix of 8 or more characters; the newest build for None."""
        ...

    def manifest(self, snapshot: str) -> Manifest:
        """The files of a snapshot."""
        ...

    def verify(self, snapshot: str) -> list[str]:
        """What is wrong with the files of a snapshot. Empty means verified."""
        ...

    def dataset(self, snapshot: str, dataset: str, group: str) -> ds.Dataset:
        """The rows of one group in a snapshot, in `SCHEMA`."""
        ...


class AsOfView(Protocol):
    """One snapshot as it looked at one moment.

    Every row it returns has `known_at <= asof`. Frames are sorted by entity, field (or
    kind) and first day. Entities without a known row are left out.
    """

    @property
    def asof(self) -> datetime:
        """The moment, in UTC."""
        ...

    @property
    def snapshot_id(self) -> str: ...

    def latest(
        self, entities: Sequence[str], fields: Sequence[str], *, lookback: int | None = None
    ) -> pl.DataFrame:
        """The newest value of each entity and field, in `VIEW_COLUMNS`.

        Newest means the latest `valid_from`, then the latest `known_at`, then the highest
        `ingest_id`. A withdrawn value is null. With `lookback`, so is a value whose
        `valid_from` is more than that many days before the day of `asof` in New York.
        """
        ...

    def history(
        self, entities: Sequence[str], fields: Sequence[str], start: date, end: date
    ) -> pl.DataFrame:
        """One row per `valid_from` from `start` to `end`, both included, in `VIEW_COLUMNS`."""
        ...

    def actions(self, entities: Sequence[str]) -> pl.DataFrame:
        """Splits and dividends that stand, in `ACTION_COLUMNS`, including announced ones
        whose ex-date is still to come. One that was called off is left out."""
        ...

    def members(self, universe: str) -> list[str]:
        """Who is known to belong on the day of `asof` in New York, sorted."""
        ...


class Source(Protocol):
    """Somewhere rows come from."""

    @property
    def name(self) -> str:
        """The `source` of its rows, which must have known-at rules."""
        ...

    def fetch(self) -> Iterable[pa.RecordBatch]:
        """Rows in `SOURCE_SCHEMA`."""
        ...

    def raw(self) -> Mapping[str, bytes]:
        """What the source sent, unchanged, by file name."""
        ...
