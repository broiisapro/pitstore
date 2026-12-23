"""Results as files that are the same on every machine, and questions that can be asked again.

`run` answers a `Query` from one snapshot. The files it gives hold no clock time and nothing
about the machine, so the same question about the same snapshot gives the same bytes.
"""

import math
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path, PurePath
from typing import Any

import polars as pl
import yaml

from pitstore.errors import NaiveTime, PitstoreError
from pitstore.parquet import write_table
from pitstore.policies import to_utc
from pitstore.qa import require_intact
from pitstore.storage import open_storage
from pitstore.store import PitStore, cross_section

DIGITS = 10
"""Significant digits in a saved result. Processors can differ in the last bits of a sum."""

_NOT_OURS = {".DS_Store"}
"""Finder puts it into every folder it shows. It's left alone."""


class UnknownFormat(PitstoreError, ValueError):
    """A file name that doesn't say Parquet or CSV."""


class InvalidQuery(PitstoreError, ValueError):
    """A file that isn't a question pitstore can answer."""


class FolderInUse(PitstoreError, ValueError):
    """A place for results that holds something else."""


@dataclass(frozen=True)
class Query:
    """A question about a `universe` or `entities` at one or more moments.

    Moments and entities are sorted and different; fields keep their order.
    """

    fields: tuple[str, ...]
    asof: tuple[datetime, ...]
    universe: str | None = None
    entities: tuple[str, ...] | None = None
    lookback: int | None = None

    @staticmethod
    def load(path: str | Path) -> "Query":
        """Read a YAML file with the names above as keys. Any other key is refused."""
        try:
            raw = yaml.safe_load(Path(path).read_bytes())
        except (yaml.YAMLError, ValueError) as error:
            raise InvalidQuery(f"{path} can't be read: {error}") from error
        try:
            return _parse(raw)
        except InvalidQuery as error:
            raise InvalidQuery(f"{path}: {error}") from None

    def to_yaml(self) -> str:
        """The same text for every way to write this question. `load` reads it back."""
        content: dict[str, Any] = {
            "universe": self.universe,
            "entities": None if self.entities is None else list(self.entities),
            "fields": list(self.fields),
            "asof": [_text(moment) for moment in self.asof],
            "lookback": self.lookback,
        }
        given = {key: value for key, value in content.items() if value is not None}
        return yaml.safe_dump(given, sort_keys=False)


def run(
    root: str, snapshot: str, query: Query, *, config: str | Path | None = None
) -> dict[str, bytes]:
    """Answer a question from a snapshot, as files by name.

    `result.csv` has one row per moment and entity, `query.yaml` the question and
    `snapshot.txt` the full id. Raises `DamagedStore` unless every file of the snapshot is
    what it was when it was built. `config` is a file with settings for a store on S3.
    """
    storage = open_storage(root, config)
    snapshot = storage.resolve(snapshot)
    require_intact(storage, snapshot)
    store = PitStore(root, config=config)
    # Calculated each time: stored features aren't part of the snapshot that was just checked.
    answers = [
        cross_section(
            store.view(moment, snapshot),
            query.fields,
            universe=query.universe,
            entities=query.entities,
            lookback=query.lookback,
        ).select(pl.lit(_text(moment)).alias("asof"), pl.all())
        for moment in query.asof
    ]
    return {
        "result.csv": to_csv(pl.concat(answers)).encode(),
        "query.yaml": query.to_yaml().encode(),
        "snapshot.txt": f"{snapshot}\n".encode(),
    }


def save(files: Mapping[str, bytes], folder: Path) -> None:
    """Write files to a folder of their own, over an earlier run's if there was one."""
    for place in (folder, *folder.parents):
        if place.exists() and not place.is_dir():
            raise FolderInUse(f"{place} is a file, and results need a folder; name another one")
    if folder.is_dir():
        others = {path.name for path in folder.iterdir()} - set(files) - _NOT_OURS
        if others:
            raise FolderInUse(f"{folder} holds other files, such as {min(others)}; name a new one")
    folder.mkdir(parents=True, exist_ok=True)
    for name, content in files.items():
        (folder / name).write_bytes(content)


def rounded(result: pl.DataFrame) -> pl.DataFrame:
    """The result with every number rounded to `DIGITS` significant digits."""
    return result.with_columns(
        pl.Series(name, [_round(value) for value in result[name]], pl.Float64)
        for name, kind in result.schema.items()
        if kind == pl.Float64
    )


def to_csv(result: pl.DataFrame) -> str:
    """The rounded result as text. Null is an empty cell."""
    return rounded(result).write_csv()


def to_file(result: pl.DataFrame, name: str) -> bytes:
    """What a file with this name should hold: the rounded result as Parquet or CSV."""
    ending = PurePath(name).suffix.lower()
    if ending == ".csv":
        return to_csv(result).encode()
    if ending == ".parquet":
        # Through lists, because Arrow's own bytes can hold leftovers below a null.
        table = pl.DataFrame(rounded(result).to_dict(as_series=False), result.schema).to_arrow()
        return write_table(table, sort_key=result.columns[:1])
    raise UnknownFormat(f"{name!r} must end in .parquet or .csv")


def _round(value: float | None) -> float | None:
    # By way of decimal text, which Python rounds the same everywhere. Multiplying by a power
    # of ten would add errors of its own. Adding 0.0 turns -0.0 into 0.0.
    if value is None or not math.isfinite(value):
        return value
    return float(f"{value:.{DIGITS - 1}e}") + 0.0


def _text(moment: datetime) -> str:
    return moment.isoformat().replace("+00:00", "Z")


def _parse(raw: Any) -> Query:
    if not isinstance(raw, dict):
        raise InvalidQuery("a query holds names and values, such as asof: 2018-06-29T22:00:00Z")
    known = {"universe", "entities", "fields", "asof", "lookback"}
    if unknown := sorted(str(key) for key in raw if key not in known):
        raise InvalidQuery(f"unknown {', '.join(unknown)}; there are {', '.join(sorted(known))}")
    universe, lookback = raw.get("universe"), raw.get("lookback")
    if (universe is None) == (raw.get("entities") is None):
        raise InvalidQuery("name either universe or entities")
    if universe is not None and not isinstance(universe, str):
        raise InvalidQuery(f"universe must be a name, not {universe!r}")
    if lookback is not None and (type(lookback) is not int or lookback < 0):
        raise InvalidQuery(f"lookback must be a number of days, not {lookback!r}")
    return Query(
        fields=_names(raw, "fields"),
        asof=_moments(raw.get("asof")),
        universe=universe,
        entities=None if universe is not None else tuple(sorted(set(_names(raw, "entities")))),
        lookback=lookback,
    )


def _names(raw: Mapping[Any, Any], key: str) -> tuple[str, ...]:
    names = raw.get(key)
    if not isinstance(names, list) or not names:
        raise InvalidQuery(f"{key} must be a list of names, not {names!r}")
    for name in names:
        if not isinstance(name, str):  # YAML reads ON and NO as true and false
            raise InvalidQuery(f"{key} holds {name!r}, which isn't text; put the name in quotes")
    return tuple(dict.fromkeys(names))


def _moments(raw: Any) -> tuple[datetime, ...]:
    listed = raw if isinstance(raw, list) else [raw]
    moments = set()
    for moment in listed:
        if not isinstance(moment, str | datetime):
            raise InvalidQuery(f"asof must look like 2018-06-29T22:00:00Z, not {moment}")
        try:
            moments.add(to_utc(moment))
        except NaiveTime:
            raise
        except ValueError as error:
            raise InvalidQuery(f"asof must look like 2018-06-29T22:00:00Z: {error}") from error
    if not moments:
        raise InvalidQuery("asof must name at least one moment")
    return tuple(sorted(moments))
