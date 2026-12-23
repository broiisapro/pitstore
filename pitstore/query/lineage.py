"""Where the answer to a question came from.

An ingest was used if it holds a row that decided something the calculation read: the
newest known version of a value, a split, a dividend or a membership. That includes a row
that takes something back, because the answer would be different without it. A row that was
replaced by a later correction wasn't used, and neither was one that wasn't known yet.
"""

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import date, datetime
from typing import Any, Protocol

import duckdb
import polars as pl
import pyarrow.compute as pc

from pitstore.policies import new_york_day
from pitstore.query.view import (
    ACTION_KINDS,
    NEWEST_PER_DAY,
    NEWEST_PER_FIELD,
    Datasets,
    SnapshotView,
    connect,
)
from pitstore.registry import REGISTRY
from pitstore.repro import Query
from pitstore.store import OpenFiles, cross_section

_LATEST = f"""
{NEWEST_PER_FIELD}
SELECT DISTINCT ingest_id
FROM newest
WHERE $lookback IS NULL OR date_diff('day', valid_from, $today) <= $lookback
"""

_PER_DAY = f"""
{NEWEST_PER_DAY}
SELECT DISTINCT ingest_id
FROM newest
"""


class Records(Datasets, Protocol):
    """What lineage needs from `Storage`."""

    def resolve(self, snapshot: str | None) -> str: ...

    def record(self, ingest_id: str) -> Mapping[str, Any]: ...


@dataclass(frozen=True)
class RawFile:
    """Something a source sent, as a path in the store."""

    path: str
    sha256: str


@dataclass(frozen=True)
class UsedIngest:
    """An ingest with a row that was used, and all raw files that came with it."""

    ingest_id: str
    source: str
    settings: Mapping[str, str]
    raw: tuple[RawFile, ...]


@dataclass(frozen=True)
class UsedFeature:
    """A feature that was computed, and the stored fields it may read."""

    name: str
    inputs: tuple[str, ...]


@dataclass(frozen=True)
class Lineage:
    """Everything the answer to one question depended on."""

    snapshot_id: str
    fields: tuple[str, ...]
    """The stored fields that were asked for by name."""
    features: tuple[UsedFeature, ...]
    ingests: tuple[UsedIngest, ...]

    def lines(self) -> list[str]:
        """The lineage as text."""
        features = [f"{used.name}: {', '.join(sorted(used.inputs))}" for used in self.features]
        return [
            f"snapshot {self.snapshot_id}",
            *_listed("features and what they read", sorted(features)),
            *_listed("stored fields", sorted(self.fields)),
            *_listed(
                "ingests and their raw files",
                [line for used in self.ingests for line in _described(used)],
            ),
        ]


def _listed(title: str, items: Sequence[str]) -> list[str]:
    return ["", f"{title}:", *(f"  {item}" for item in items or ["none"])]


def _described(used: UsedIngest) -> list[str]:
    settings = ", ".join(f"{name}={value}" for name, value in sorted(used.settings.items()))
    title = f"{used.ingest_id} ({settings})" if settings else used.ingest_id
    return [title, *(f"  {file.path} {file.sha256}" for file in used.raw)]


def lineage(storage: Records, snapshot: str | None, query: Query) -> Lineage:
    """Answer a question again and note which ingests and features it took."""
    snapshot_id = storage.resolve(snapshot)
    ingests = []
    for ingest_id in used_ingests(storage, snapshot_id, query):
        record = storage.record(ingest_id)
        raw = tuple(RawFile(file["path"], file["sha256"]) for file in record["raw"])
        ingests.append(UsedIngest(ingest_id, record["source"], dict(record["settings"]), raw))
    computed = [name for name in query.fields if name in REGISTRY.names()]
    return Lineage(
        snapshot_id,
        tuple(name for name in query.fields if name not in computed),
        tuple(UsedFeature(name, REGISTRY.get(name).inputs) for name in computed),
        tuple(ingests),
    )


def used_ingests(storage: Datasets, snapshot_id: str, query: Query) -> list[str]:
    """The ids of the ingests that gave a row that was used, oldest first."""
    files, connection = OpenFiles(storage), connect()
    used: set[str] = set()
    for moment in query.asof:
        view = _TracingView(files, snapshot_id, moment, connection, query.lookback)
        cross_section(
            view,
            query.fields,
            universe=query.universe,
            entities=query.entities,
            lookback=query.lookback,
        )
        used |= view.used
    return sorted(used)


class _TracingView(SnapshotView):
    """A view that notes the ingests its answers came from.

    `lookback` is that of the whole question: a newest value that's too old for it is as
    good as unknown, so its ingest wasn't used.
    """

    def __init__(
        self,
        storage: Datasets,
        snapshot_id: str,
        asof: datetime,
        connection: duckdb.DuckDBPyConnection,
        lookback: int | None,
    ) -> None:
        super().__init__(storage, snapshot_id, asof, connection)
        self.used: set[str] = set()
        self._today = new_york_day(self.asof)
        self._lookback = lookback

    def latest(
        self, entities: Sequence[str], fields: Sequence[str], *, lookback: int | None = None
    ) -> pl.DataFrame:
        extra = {"today": self._today, "lookback": self._lookback}
        self._note(_LATEST, entities, fields, extra)
        return super().latest(entities, fields, lookback=lookback)

    def history(
        self, entities: Sequence[str], fields: Sequence[str], start: date, end: date
    ) -> pl.DataFrame:
        day = pc.field("valid_from")
        self._note(_PER_DAY, entities, fields, days=(day >= start) & (day <= end))
        return super().history(entities, fields, start, end)

    def actions(self, entities: Sequence[str]) -> pl.DataFrame:
        self._note(_PER_DAY, entities, ACTION_KINDS)
        return super().actions(entities)

    def members(self, universe: str) -> list[str]:
        found = super().members(universe)  # refuses an unknown universe
        # A membership that hasn't begun changes nothing yet.
        self._note(_PER_DAY, None, [universe], days=pc.field("valid_from") <= self._today)
        return found

    def _note(
        self,
        query: str,
        entities: Sequence[str] | None,
        fields: Sequence[str],
        extra: Mapping[str, Any] | None = None,
        days: pc.Expression | None = None,
    ) -> None:
        columns = {"ingest_id": pl.String()}
        found = self._ask(query, entities, fields, columns, extra or {}, days)
        self.used.update(found["ingest_id"])
