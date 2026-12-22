"""Where files go, as paths relative to the root of a store.

    data/<dataset>/<group>/<year of valid_from>/<ingest_id>.parquet
    raw/<ingest_id>/...            what the source sent, unchanged
    ingests/<ingest_id>.json       source, settings, row counts and files of one ingest
    snapshots/<snapshot_id>.json   the manifest of one build
    LATEST                         the id of the newest build

Paths always use forward slashes, so they are also object names.
"""

import re
from collections.abc import Iterator
from typing import NamedTuple

import pyarrow as pa
import pyarrow.compute as pc

from pitstore.errors import InvalidPath
from pitstore.model import FIELDS, MEMBERSHIP, Group, group_of

LATEST = "LATEST"
GROUPS = tuple(sorted({*FIELDS.values(), MEMBERSHIP}))
"""Every dataset and group a store can hold."""

_INGEST_ID = re.compile(r"(\d{6})-([a-z]+)-([0-9a-f]{8})")
_SHA256 = re.compile(r"[0-9a-f]{64}")
_DATA_PATH = re.compile(r"data/([a-z]+)/([a-z]+)/(\d{4})/([^/]+)\.parquet")


class DataPath(NamedTuple):
    """What the path of a data file says about its rows."""

    dataset: str
    group: str
    year: int
    ingest_id: str


class IngestId(NamedTuple):
    """The parts of an `ingest_id`."""

    number: int
    source: str
    digest: str


def make_ingest_id(number: int, source: str, digest: str) -> str:
    """`<6-digit number>-<source>-<first 8 of the digest of the rows>`."""
    made = f"{number:06d}-{source}-{digest[:8]}"
    if number < 1:
        raise InvalidPath(f"ingests are numbered from 1, not {number}")
    parse_ingest_id(made)
    return made


def parse_ingest_id(ingest_id: str) -> IngestId:
    match = _INGEST_ID.fullmatch(ingest_id)
    if match is None:
        raise InvalidPath(f"{ingest_id!r} is not an ingest id")
    return IngestId(int(match[1]), match[2], match[3])


def data_path(dataset: str, group: str, year: int, ingest_id: str) -> str:
    if Group(dataset, group) not in GROUPS:
        raise InvalidPath(f"there is no {dataset}/{group}")
    if not 1000 <= year <= 9999:
        raise InvalidPath(f"{year} is not a year")
    parse_ingest_id(ingest_id)
    return f"data/{dataset}/{group}/{year}/{ingest_id}.parquet"


def parse_data_path(path: str) -> DataPath:
    match = _DATA_PATH.fullmatch(path)
    if match is None:
        raise InvalidPath(f"{path!r} is not the path of a data file")
    parts = DataPath(match[1], match[2], int(match[3]), match[4])
    data_path(*parts)
    return parts


def raw_path(ingest_id: str, name: str) -> str:
    """Where a source's own file goes. `name` may have folders, but can't leave the ingest."""
    parse_ingest_id(ingest_id)
    return f"raw/{ingest_id}/{check_relative(name)}"


def ingest_path(ingest_id: str) -> str:
    parse_ingest_id(ingest_id)
    return f"ingests/{ingest_id}.json"


def snapshot_path(snapshot_id: str) -> str:
    if not _SHA256.fullmatch(snapshot_id):
        raise InvalidPath(f"{snapshot_id!r} is not a full snapshot id")
    return f"snapshots/{snapshot_id}.json"


def check_relative(path: str) -> str:
    """Return `path` if it stays below where it starts, whatever it's joined to."""
    if "\\" in path or any(part in {"", ".", ".."} for part in path.split("/")):
        raise InvalidPath(f"{path!r} is not a plain relative path")
    return path


def partitions(table: pa.Table) -> Iterator[tuple[Group, int, pa.Table]]:
    """Split rows into the pieces that become one file each, in a fixed order."""
    fields = pc.unique(table["field"]).to_pylist()
    by_group: dict[Group, list[str]] = {}
    for field in sorted(fields):
        by_group.setdefault(group_of(field), []).append(field)
    for group in sorted(by_group):
        rows = table.filter(pc.is_in(table["field"], pa.array(by_group[group], pa.string())))
        years = pc.year(rows["valid_from"])
        for year in sorted(pc.unique(years).to_pylist()):
            yield group, year, rows.filter(pc.equal(years, year))
