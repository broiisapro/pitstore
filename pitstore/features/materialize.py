"""Keeps the values of features in the store, so that they're worked out once.

A stored value is found by a key made of everything it depends on: the snapshot, the moment,
the code of the feature, the code that reads the store and the versions of the libraries. When
one of those changes the key does too, so an old value isn't found any more and never has to be
thrown away.
"""

import hashlib
import json
import platform
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from datetime import datetime
from importlib.metadata import version
from typing import NamedTuple, Protocol

import polars as pl
import pyarrow as pa
import pyarrow.compute as pc

from pitstore.errors import NotAList
from pitstore.features.code import code_hash, reading_hash
from pitstore.features.evaluation import evaluate
from pitstore.interfaces import AsOfView, as_names
from pitstore.layout import GROUPS
from pitstore.policies import to_utc
from pitstore.query import Datasets, SnapshotView, connect
from pitstore.registry import REGISTRY

_LIBRARIES = ("duckdb", "exchange_calendars", "numpy", "pitstore", "polars", "pyarrow")
_MADE_WITH = {
    **{name: version(name) for name in _LIBRARIES},
    # NumPy's logarithm may differ in the last bit between kinds of processor.
    "machine": f"{platform.system()} {platform.machine()}",
}


class DerivedFiles(Datasets, Protocol):
    """What's needed from a store. The one from `open_storage` has it."""

    def resolve(self, snapshot: str | None) -> str: ...

    def put_derived(self, feature: str, key: str, rows: pa.Table) -> None: ...

    def get_derived(self, feature: str, key: str) -> pa.Table | None: ...


class Stored(NamedTuple):
    """One feature at one moment, for every entity in the snapshot."""

    feature: str
    asof: datetime


@dataclass(frozen=True)
class Report:
    """What `materialize` did."""

    snapshot_id: str
    calculated: tuple[Stored, ...]
    already_there: tuple[Stored, ...]

    def __str__(self) -> str:
        return (
            f"snapshot {self.snapshot_id}: calculated {len(self.calculated)}, "
            f"already there {len(self.already_there)}"
        )


def materialize(
    store: DerivedFiles,
    names: Sequence[str],
    asofs: Iterable[str | datetime],
    *,
    snapshot: str | None = None,
) -> Report:
    """Store these features at these moments, for every entity in the snapshot.

    What's there already isn't calculated again. After an interruption, ask again: every
    feature is written as soon as its moment is worked out.
    """
    if isinstance(asofs, str):
        raise NotAList(f"asofs is a list of moments, not the text {asofs!r}")
    as_names(names)  # refuses a single string
    moments = sorted({to_utc(asof) for asof in asofs})
    wanted = list(dict.fromkeys(names))
    for name in wanted:
        REGISTRY.get(name)  # refuses an unknown name before anything is written
    snapshot_id = store.resolve(snapshot)
    connection = connect()
    entities: list[str] | None = None
    calculated: list[Stored] = []
    already_there: list[Stored] = []
    for asof in moments:
        keys = {name: derived_key(name, snapshot_id, asof) for name in wanted}
        missing = [name for name in wanted if store.get_derived(name, keys[name]) is None]
        already_there += [Stored(name, asof) for name in wanted if name not in missing]
        if not missing:
            continue
        if entities is None:
            entities = _every_entity(store, snapshot_id)
        values = evaluate(missing, SnapshotView(store, snapshot_id, asof, connection), entities)
        for name in missing:
            rows = values.select("entity_id", pl.col(name).alias("value"))
            store.put_derived(name, keys[name], rows.to_arrow())
            calculated.append(Stored(name, asof))
    return Report(snapshot_id, tuple(calculated), tuple(already_there))


def evaluate_stored(
    store: DerivedFiles, names: Sequence[str], view: AsOfView, entities: Sequence[str]
) -> pl.DataFrame:
    """The same as `evaluate`, but what's stored is read and only the rest is calculated.

    Nothing is written. Stored values are only used for a plain `SnapshotView`. Another view
    can have the same snapshot and moment and still show something else, like one that leaves
    out old prices.
    """
    if type(view) is not SnapshotView:
        return evaluate(names, view, entities)
    wanted = as_names(entities)
    as_names(names)  # refuses a single string
    columns = list(dict.fromkeys(names))
    found: dict[str, pl.Series] = {}
    for name in columns:
        table = store.get_derived(name, derived_key(name, view.snapshot_id, view.asof))
        if table is not None:
            found[name] = _pick(name, pl.DataFrame(table), view, wanted)
    fresh = evaluate([name for name in columns if name not in found], view, wanted)
    return fresh.with_columns(**found).select("entity_id", *columns)


def derived_key(name: str, snapshot_id: str, asof: datetime) -> str:
    """SHA-256 of everything the values of a feature depend on, as 64 hex digits."""
    parts = {
        "asof": to_utc(asof).isoformat(),
        "code": code_hash(name),
        "made_with": _MADE_WITH,
        "reading": reading_hash(),
        "snapshot": snapshot_id,
    }
    return hashlib.sha256(json.dumps(parts, sort_keys=True).encode()).hexdigest()


def _pick(name: str, stored: pl.DataFrame, view: AsOfView, wanted: list[str]) -> pl.Series:
    """The values of the wanted entities, in their order."""
    rows = stored.filter(pl.col("entity_id").is_in(wanted))
    # The snapshot has no row about these, but a feature like an exchange rate has a value
    # for any entity.
    unknown = sorted(set(wanted) - set(rows["entity_id"]))
    if unknown:
        extra = evaluate([name], view, unknown).rename({name: "value"})
        rows = pl.concat([rows, extra]).sort("entity_id")
    return rows["value"]


def _every_entity(store: DerivedFiles, snapshot_id: str) -> list[str]:
    found: set[str] = set()
    for group in GROUPS:
        rows = store.dataset(snapshot_id, *group)
        for batch in rows.to_batches(columns=["entity_id"]):
            found.update(pc.unique(batch.column("entity_id")).to_pylist())
    return sorted(found)
