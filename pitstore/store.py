"""`PitStore`: every question about the past goes through here."""

from collections.abc import Sequence
from datetime import date, datetime
from pathlib import Path

import polars as pl
import pyarrow.dataset as ds
import pyarrow.fs as pafs

from pitstore.errors import UnknownField
from pitstore.features import evaluate, evaluate_history, history_names
from pitstore.features.materialize import DerivedFiles, evaluate_stored
from pitstore.interfaces import AsOfView, as_names
from pitstore.layout import GROUPS
from pitstore.model import FIELDS
from pitstore.policies import new_york_day, to_utc
from pitstore.query import Datasets, SnapshotView, connect
from pitstore.registry import REGISTRY
from pitstore.storage import open_storage


class PitStore:
    """Answers from one store, each from one snapshot as it looked at one moment.

    `asof` is a datetime with a time zone or text like `2018-06-29T22:00:00Z`. `snapshot` is
    an id, the first 8 or more characters of one, or None for the newest build.

    A name is looked up among the features first and then among the stored fields. Only
    `fx_usdcad` is both.
    """

    def __init__(
        self,
        root: str | Path,
        *,
        threads: int | None = None,
        config: str | Path | None = None,
    ) -> None:
        """`root` is a folder, or `s3://bucket/prefix` with a settings file as `config`.

        `threads` limits DuckDB, which otherwise uses every core. Answers don't change.
        """
        self._storage = open_storage(str(root), config)
        self._files = OpenFiles(self._storage)
        self._connection = connect(threads)

    def resolve(self, snapshot: str | None = None) -> str:
        """The full id of the snapshot that a question with this `snapshot` is answered from."""
        return self._storage.resolve(snapshot)

    def view(self, asof: str | datetime, snapshot: str | None = None) -> AsOfView:
        """Everything known at `asof`, for questions the other methods don't cover."""
        return SnapshotView(self._files, self.resolve(snapshot), to_utc(asof), self._connection)

    def features(
        self,
        *,
        fields: Sequence[str],
        asof: str | datetime,
        universe: str | None = None,
        entities: Sequence[str] | None = None,
        snapshot: str | None = None,
        lookback: int | None = None,
    ) -> pl.DataFrame:
        """`entity_id` and a column for each field, one row per entity, sorted by entity.

        Name a `universe`, for its members at `asof`, or `entities`. What isn't known is
        null. With `lookback`, a newest value whose `valid_from` is more than that many days
        before `asof` counts as not known, also inside a feature.
        """
        view = self.view(asof, snapshot)
        return cross_section(
            view,
            fields,
            universe=universe,
            entities=entities,
            lookback=lookback,
            store=self._storage if self._has_stored_features(view.snapshot_id) else None,
        )

    def history(
        self,
        entity: str,
        field: str,
        start: str | date,
        end: str | date,
        asof: str | datetime,
        snapshot: str | None = None,
    ) -> pl.DataFrame:
        """`entity_id`, `day` and `value` from `start` to `end`, as it all looked at `asof`.

        Both ends are included. For a feature `day` is a trading session, for a stored field
        it's the `valid_from`.
        """
        first, last = _day(start), _day(end)
        if field in history_names() or field in REGISTRY.names():
            series = evaluate_history(field, self.view(asof, snapshot), entity, first, last)
            return series.rename({"session": "day"})
        _check_stored(field)
        rows = self.view(asof, snapshot).history([entity], [field], first, last)
        return rows.select("entity_id", pl.col("valid_from").alias("day"), "value")

    def _has_stored_features(self, snapshot: str) -> bool:
        """Whether `materialize` ever stored anything here.

        The key of a stored value takes much longer to make than this does. It's asked every
        time, because another program can store the first one at any moment.
        """
        filesystem = self._files.dataset(snapshot, *GROUPS[0]).filesystem
        return bool(filesystem.get_file_info("derived").type == pafs.FileType.Directory)


def cross_section(
    view: AsOfView,
    fields: Sequence[str],
    *,
    universe: str | None = None,
    entities: Sequence[str] | None = None,
    lookback: int | None = None,
    store: DerivedFiles | None = None,
) -> pl.DataFrame:
    """What `PitStore.features` returns, computed from nothing but a view.

    With a `store`, features that `materialize` stored are read from it instead. They're the
    same to the last bit.
    """
    as_names(fields)  # refuses a single string
    names = list(dict.fromkeys(fields))
    derived = [name for name in names if name in REGISTRY.names()]
    stored = [name for name in names if name not in derived]
    for name in stored:
        _check_stored(name)
    if universe is not None and entities is None:
        wanted = view.members(universe)
    elif entities is not None and universe is None:
        wanted = as_names(entities)
    else:
        raise ValueError("name either a universe or entities")
    if lookback is not None:
        view = _RecentView(view, lookback)
    if store is None:
        answer = evaluate(derived, view, wanted)
    else:
        answer = evaluate_stored(store, derived, view, wanted)
    latest = view.latest(wanted, stored)
    for name in stored:
        column = latest.filter(pl.col("field") == name)
        answer = answer.join(
            column.select("entity_id", pl.col("value").alias(name)),
            on="entity_id",
            how="left",
            maintain_order="left",
        )
    return answer.select("entity_id", *names)


class OpenFiles:
    """Keeps the files of a snapshot open, because they never change.

    Opening them means reading the manifest and the end of every file, each time.
    """

    def __init__(self, storage: Datasets) -> None:
        self._storage = storage
        self._opened: dict[tuple[str, str, str], ds.Dataset] = {}

    def dataset(self, snapshot: str, dataset: str, group: str) -> ds.Dataset:
        key = (snapshot, dataset, group)
        if key not in self._opened:
            self._opened[key] = self._storage.dataset(*key)
        return self._opened[key]


class _RecentView:
    """A view in which a newest value that's too old was never known.

    The whole row is left out. If only its value were null, a feature would still find the
    day of the old price and start from there.
    """

    def __init__(self, view: AsOfView, lookback: int) -> None:
        if lookback < 0:
            raise ValueError(f"lookback is a number of days, not {lookback}")
        self._view = view
        self._lookback = lookback

    @property
    def asof(self) -> datetime:
        return self._view.asof

    @property
    def snapshot_id(self) -> str:
        return self._view.snapshot_id

    def latest(
        self, entities: Sequence[str], fields: Sequence[str], *, lookback: int | None = None
    ) -> pl.DataFrame:
        rows = self._view.latest(entities, fields, lookback=lookback)
        age = pl.lit(new_york_day(self.asof)) - pl.col("valid_from")
        return rows.filter(age.dt.total_days() <= self._lookback)

    def history(
        self, entities: Sequence[str], fields: Sequence[str], start: date, end: date
    ) -> pl.DataFrame:
        return self._view.history(entities, fields, start, end)

    def actions(self, entities: Sequence[str]) -> pl.DataFrame:
        return self._view.actions(entities)

    def members(self, universe: str) -> list[str]:
        return self._view.members(universe)


def _check_stored(name: str) -> None:
    if name in FIELDS:
        return
    if name in history_names():
        raise UnknownField(f"{name} is only a series; ask history() for it")
    known = ", ".join(sorted({*FIELDS, *REGISTRY.names()}))
    raise UnknownField(f"unknown field {name!r}; there are {known}")


def _day(day: str | date) -> date:
    parsed = date.fromisoformat(day) if isinstance(day, str) else day
    if isinstance(parsed, datetime):
        raise ValueError(f"start and end are days, not moments like {day}")
    return parsed
