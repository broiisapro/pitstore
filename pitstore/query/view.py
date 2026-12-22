"""One snapshot as it looked at one moment, answered by DuckDB.

Every query starts from `known_at <= $asof` and numbers the rows that are left, newest
first. The ORDER BY of that numbering is the whole as-of rule. `pitstore.testing.MemoryView`
gives the same answers with plain loops, and the tests compare the two.
"""

from collections.abc import Iterable, Mapping, Sequence
from datetime import datetime
from typing import Any, Protocol

import duckdb
import polars as pl
import pyarrow.dataset as ds

from pitstore.interfaces import ACTION_COLUMNS, VIEW_COLUMNS
from pitstore.model import FIELDS, Group, group_of
from pitstore.policies import new_york_day, to_utc

_LATEST = """
SELECT
    entity_id,
    field,
    CASE WHEN date_diff('day', valid_from, $today) > $lookback THEN NULL ELSE value END AS value,
    valid_from,
    valid_to,
    known_at
FROM facts
WHERE known_at <= $asof
    AND entity_id IN (SELECT unnest($entities::VARCHAR[]))
    AND field IN (SELECT unnest($fields::VARCHAR[]))
QUALIFY row_number() OVER (
    PARTITION BY entity_id, field
    ORDER BY valid_from DESC, known_at DESC, ingest_id DESC
) = 1
"""
"""Without a lookback the comparison is with NULL, so the value stays."""

_ACTIONS = """
WITH newest AS (
    SELECT entity_id, field AS kind, value, valid_from AS ex_date, known_at
    FROM facts
    WHERE known_at <= $asof
        AND entity_id IN (SELECT unnest($entities::VARCHAR[]))
        AND field IN (SELECT unnest($fields::VARCHAR[]))
    QUALIFY row_number() OVER (
        PARTITION BY entity_id, field, valid_from
        ORDER BY known_at DESC, ingest_id DESC
    ) = 1
)
FROM newest WHERE value IS NOT NULL
"""
"""Null means called off. Dropping it any earlier would bring the older version back."""

_EVENTS = Group("actions", "events")
_KINDS = tuple(sorted(field for field, group in FIELDS.items() if group == _EVENTS))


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
        extra = {"today": new_york_day(self._asof), "lookback": lookback}
        return self._ask(_LATEST, entities, fields, VIEW_COLUMNS, extra)

    def actions(self, entities: Sequence[str]) -> pl.DataFrame:
        """Splits and dividends that stand. See `AsOfView.actions`."""
        return self._ask(_ACTIONS, entities, _KINDS, ACTION_COLUMNS, {})

    def _ask(
        self,
        query: str,
        entities: Iterable[str],
        fields: Iterable[str],
        columns: Mapping[str, pl.DataType],
        extra: Mapping[str, Any],
    ) -> pl.DataFrame:
        """Run a query on every group that holds one of the fields, and sort the answers."""
        by_group: dict[Group, set[str]] = {}
        for field in fields:
            by_group.setdefault(group_of(field), set()).add(field)
        wanted = {"asof": self._asof, "entities": sorted(set(entities)), **extra}
        answers = [pl.DataFrame(schema=dict(columns))]
        for group, names in by_group.items():
            rows = self._storage.dataset(self._snapshot_id, *group)
            # A cursor has its own tables, so views can share a connection.
            with self._connection.cursor() as cursor:
                cursor.register("facts", rows)
                answer = cursor.sql(query, params={**wanted, "fields": sorted(names)}).pl()
            # DuckDB labels times with the machine's zone. The cast puts them back in UTC.
            answers.append(answer.cast(dict(columns)))
        # Entity, field or kind, then the first day: DuckDB returns rows in any order.
        order = [name for name in columns if name in ("entity_id", "field", "kind")]
        order += [name for name in columns if name in ("valid_from", "ex_date")]
        return pl.concat(answers).sort(order)
