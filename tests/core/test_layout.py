"""Where files go."""

from datetime import date
from typing import Any

import pytest

from pitstore import layout
from pitstore.errors import InvalidPath
from pitstore.layout import DataPath
from pitstore.model import MEMBERSHIP, SCHEMA, Group
from tests.core.test_model import table

INGEST = "000012-tiingo-0a1b2c3d"


def test_paths() -> None:
    path = layout.data_path("facts", "price", 2018, INGEST)
    assert path == f"data/facts/price/2018/{INGEST}.parquet"
    assert layout.parse_data_path(path) == DataPath("facts", "price", 2018, INGEST)
    assert layout.raw_path(INGEST, "daily/AAPL.json") == f"raw/{INGEST}/daily/AAPL.json"
    assert layout.ingest_path(INGEST) == f"ingests/{INGEST}.json"
    assert layout.snapshot_path("ab" * 32) == f"snapshots/{'ab' * 32}.json"
    assert layout.LATEST == "LATEST"


def test_ingest_ids() -> None:
    made = layout.make_ingest_id(12, "tiingo", "0a1b2c3d" + "0" * 56)
    assert made == INGEST
    assert layout.parse_ingest_id(INGEST) == (12, "tiingo", "0a1b2c3d")


@pytest.mark.parametrize(
    "call",
    [
        (layout.raw_path, INGEST, "../../etc/passwd"),
        (layout.raw_path, INGEST, "/etc/passwd"),
        (layout.raw_path, INGEST, "a//b"),
        (layout.raw_path, INGEST, ""),
        (layout.raw_path, INGEST, "a\\b"),
        (layout.raw_path, "../x", "a"),
        (layout.ingest_path, "000012-tiingo"),
        (layout.snapshot_path, "ab"),
        (layout.data_path, "facts", "prices", 2018, INGEST),
        (layout.data_path, "facts", "events", 2018, INGEST),
        (layout.data_path, "facts", "price", 18, INGEST),
        (layout.parse_data_path, f"data/facts/price/2018/{INGEST}.json"),
        (layout.parse_data_path, f"raw/facts/price/2018/{INGEST}.parquet"),
        (layout.parse_data_path, "data/facts/price"),
        (layout.make_ingest_id, 0, "tiingo", "a" * 64),
        (layout.make_ingest_id, 1_000_000, "tiingo", "a" * 64),
        (layout.make_ingest_id, 1, "Tiingo", "a" * 64),
        (layout.make_ingest_id, 1, "tiingo", "a" * 7),
    ],
)
def test_names_that_do_not_fit(call: tuple[Any, ...]) -> None:
    with pytest.raises(InvalidPath):
        call[0](*call[1:])


def test_rows_are_split_by_group_and_year() -> None:
    rows = table(
        {},
        {"valid_from": date(2017, 12, 29), "valid_to": None},
        {"field": "volume"},
        {"field": "split"},
        {"field": "synth_all", "valid_to": None},
    )
    parts = list(layout.partitions(rows))
    assert [(group, year, part.num_rows) for group, year, part in parts] == [
        (Group("actions", "events"), 2018, 1),
        (Group("facts", "price"), 2017, 1),
        (Group("facts", "price"), 2018, 2),
        (MEMBERSHIP, 2018, 1),
    ]
    assert all(part.schema == SCHEMA for _, _, part in parts)
    assert list(layout.partitions(SCHEMA.empty_table())) == []
