"""One snapshot as it looked at one moment, answered by DuckDB.

Every query starts from `known_at <= $asof` and numbers the rows that are left, newest
first. The ORDER BY of that numbering is the whole as-of rule. `pitstore.testing.MemoryView`
gives the same answers with plain loops, and the tests compare the two.
"""

from collections.abc import Mapping, Sequence
from datetime import date, datetime
from typing import Any, Protocol

import duckdb
import polars as pl
import pyarrow as pa
import pyarrow.compute as pc
import pyarrow.dataset as ds

from pitstore.errors import UnknownField
from pitstore.interfaces import ACTION_COLUMNS, VIEW_COLUMNS, as_names
from pitstore.model import FIELDS, UNIVERSES, Group, group_of
from pitstore.policies import new_york_day, to_utc

NEWEST_PER_FIELD = """
WITH newest AS (
    FROM facts
    WHERE known_at <= $asof
    QUALIFY row_number() OVER (
        PARTITION BY entity_id, field
        ORDER BY valid_from DESC, known_at DESC, ingest_id DESC
    ) = 1
)
"""
"""The one row that answers `latest`, for each entity and field."""

NEWEST_PER_DAY = """
WITH newest AS (
    FROM facts
    WHERE known_at <= $asof
    QUALIFY row_number() OVER (
        PARTITION BY entity_id, field, valid_from
        ORDER BY known_at DESC, ingest_id DESC
    ) = 1
)
"""
"""The newest known version of everything that starts on one day.

Conditions on the value come after this. Any earlier, a withdrawn row would be dropped and
the version it replaced would come back.
"""

_LATEST = f"""
{NEWEST_PER_FIELD}
SELECT
    entity_id,
    field,
    CASE WHEN date_diff('day', valid_from, $today) > $lookback THEN NULL ELSE value END AS value,
    valid_from,
    valid_to,
    known_at
FROM newest
"""
"""Without a lookback the comparison is with NULL, so the value stays."""

_HISTORY = f"""
{NEWEST_PER_DAY}
SELECT entity_id, field, value, valid_from, valid_to, known_at
FROM newest
"""
"""The range is applied while reading. It keeps or drops all versions of a day together."""

_ACTIONS = f"""
{NEWEST_PER_DAY}
SELECT entity_id, field AS kind, value, valid_from AS ex_date, known_at
FROM newest
WHERE value IS NOT NULL
"""

_MEMBERS = f"""
{NEWEST_PER_DAY}
SELECT DISTINCT entity_id
FROM newest
WHERE value IS NOT NULL
    AND valid_from <= $today
    AND (valid_to IS NULL OR $today < valid_to)
"""

RECENT_DAYS = 370
"""How far back `latest` looks at first. Only the speed depends on it, never the answer."""

_EVENTS = Group("actions", "events")
ACTION_KINDS = tuple(sorted(field for field, group in FIELDS.items() if group == _EVENTS))


class Datasets(Protocol):
    """The one thing a view needs from `Storage`."""

    def dataset(self, snapshot: str, dataset: str, group: str) -> ds.Dataset: ...


def connect(threads: int | None = None) -> duckdb.DuckDBPyConnection:
    """An in-memory DuckDB that never downloads anything. By default it uses every core."""
    config: dict[str, Any] = {"autoinstall_known_extensions": False}
    if threads is not None:
        config["threads"] = threads
    return duckdb.connect(":memory:", config=config)


class SnapshotView:
    """The rows of one snapshot that were known at `asof`.

    `snapshot_id` is a full id. Views may share a `connection`, also between threads.
    """

    def __init__(
        self,
        storage: Datasets,
        snapshot_id: str,
        asof: datetime,
        connection: duckdb.DuckDBPyConnection | None = None,
    ) -> None:
        self._asof = to_utc(asof)
        self._storage = storage
        self._snapshot_id = snapshot_id
        self._connection = connection or connect()

    @property
    def asof(self) -> datetime:
        return self._asof

    @property
    def snapshot_id(self) -> str:
        return self._snapshot_id

    def latest(
        self, entities: Sequence[str], fields: Sequence[str], *, lookback: int | None = None
    ) -> pl.DataFrame:
        """The newest value of each entity and field. See `AsOfView.latest`."""
        if lookback is not None and lookback < 0:
            raise ValueError(f"lookback is a number of days, not {lookback}")
        wanted = {(entity, field) for entity in as_names(entities) for field in as_names(fields)}
        today = new_york_day(self._asof)
        extra = {"today": today, "lookback": lookback}
        # The answer is the row with the latest `valid_from`. If a known one is recent, no
        # older row can be the answer, so most of the history needn't be read.
        since = date.fromordinal(max(today.toordinal() - RECENT_DAYS, 1))
        day = pc.field("valid_from")
        recent = self._ask(_LATEST, entities, fields, VIEW_COLUMNS, extra, day >= since)
        found = recent.select("entity_id", "field")
        missing = wanted - set(found.iter_rows())
        if not missing:
            return recent
        older = self._ask(
            _LATEST,
            [entity for entity, _ in missing],
            [field for _, field in missing],
            VIEW_COLUMNS,
            extra,
            day < since,
        )
        # Both lists together also name pairs that aren't missing.
        older = older.join(found, on=["entity_id", "field"], how="anti")
        return pl.concat([recent, older]).sort("entity_id", "field")

    def history(
        self, entities: Sequence[str], fields: Sequence[str], start: date, end: date
    ) -> pl.DataFrame:
        """One row per `valid_from`, both ends included. See `AsOfView.history`."""
        day = pc.field("valid_from")
        return self._ask(
            _HISTORY, entities, fields, VIEW_COLUMNS, {}, (day >= start) & (day <= end)
        )

    def actions(self, entities: Sequence[str]) -> pl.DataFrame:
        """Splits and dividends that stand. See `AsOfView.actions`."""
        return self._ask(_ACTIONS, entities, ACTION_KINDS, ACTION_COLUMNS, {})

    def members(self, universe: str) -> list[str]:
        """Who is known to belong on the day of `asof` in New York, sorted."""
        if universe not in UNIVERSES:
            raise UnknownField(f"unknown universe {universe!r}")
        columns = {"entity_id": VIEW_COLUMNS["entity_id"]}
        found = self._ask(_MEMBERS, None, [universe], columns, {"today": new_york_day(self._asof)})
        return found["entity_id"].to_list()

    def _ask(
        self,
        query: str,
        entities: Sequence[str] | None,
        fields: Sequence[str],
        columns: Mapping[str, pl.DataType],
        extra: Mapping[str, Any],
        days: pc.Expression | None = None,
    ) -> pl.DataFrame:
        """Run a query on every group that holds one of the fields, and sort the answers.

        None for `entities` means all of them, and for `days` every `valid_from`.
        """
        by_group: dict[Group, list[str]] = {}
        for field in as_names(fields):
            by_group.setdefault(group_of(field), []).append(field)
        chosen = None if entities is None else as_names(entities)
        answers = [pl.DataFrame(schema=dict(columns))]
        for group, in_group in by_group.items():
            wanted = _among("field", in_group)
            if chosen is not None:
                wanted &= _among("entity_id", chosen)
            if days is not None:
                wanted &= days
            rows = self._storage.dataset(self._snapshot_id, *group).filter(wanted)
            # A cursor has its own tables, so views can share a connection.
            with self._connection.cursor() as cursor:
                cursor.register("facts", rows)
                answer = cursor.sql(query, params={"asof": self._asof, **extra}).pl()
            # DuckDB labels times with the machine's zone. The cast puts them back in UTC.
            answers.append(answer.cast(dict(columns)))
        # Names first, then the first day: DuckDB returns rows in any order.
        order = [name for name in columns if name in ("entity_id", "field", "kind", "ingest_id")]
        order += [name for name in columns if name in ("valid_from", "ex_date")]
        return pl.concat(answers).sort(order)


def _among(column: str, names: Sequence[str]) -> pc.Expression:
    """The type is given because an empty list has none of its own."""
    return pc.field(column).isin(pa.array(names, pa.string()))
