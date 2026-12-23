"""What one snapshot has that another doesn't."""

from collections.abc import Iterator
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any

import pyarrow as pa
import pytest

from pitstore.errors import SnapshotNotFound
from pitstore.model import SOURCE_SCHEMA
from pitstore.storage import FieldDiff, SnapshotDiff, Store, diff
from tests.test_storage_s3 import BACKENDS, a_place, open_at

PRICE = "facts", "price"
REPORTS = "facts", "fundamental"


def close(
    day: int, value: float | None, late: int = 0, entity: str = "SYN000001"
) -> dict[str, Any]:
    start = date(2018, 1, day)
    return {
        "entity_id": entity,
        "field": "close",
        "value": value,
        "valid_from": start,
        "valid_to": start + timedelta(days=1),
        "known_at": datetime(2018, 1, day, 23, tzinfo=UTC) + timedelta(days=late),
        "source": "synthetic",
    }


def income(value: float, known: datetime) -> dict[str, Any]:
    return close(1, value) | {
        "field": "net_income_fy",
        "valid_from": date(2017, 1, 1),
        "valid_to": date(2018, 1, 1),
        "known_at": known,
    }


def member(until: date | None, known: datetime) -> dict[str, Any]:
    start = date(2018, 1, 2)
    return close(2, 1.0) | {
        "field": "synth_all", "valid_from": start, "valid_to": until, "known_at": known,
    }  # fmt: skip


REPORTED = income(100.0, datetime(2018, 2, 1, 22, tzinfo=UTC))
RESTATED = income(90.0, datetime(2018, 8, 1, 22, tzinfo=UTC))


@pytest.fixture(params=BACKENDS)
def storage(request: pytest.FixtureRequest, tmp_path: Path) -> Iterator[Store]:
    with a_place(request.param, tmp_path) as place:
        yield open_at(place)


def add(storage: Store, *rows: dict[str, Any]) -> str:
    storage.append("synthetic", pa.Table.from_pylist(list(rows), SOURCE_SCHEMA))
    return storage.build()


def test_one_price_file_and_one_restatement(storage: Store) -> None:
    a = add(storage, close(2, 10.0), close(3, 11.0), REPORTED)
    add(storage, close(4, 12.0), close(5, 13.0))
    b = add(storage, RESTATED)
    found = diff(storage, a, b)
    second, third = storage.ingests()[1:]
    assert (found.a, found.b) == (a, b)
    assert [entry.path for entry in found.added] == [
        f"data/facts/fundamental/2017/{third}.parquet",
        f"data/facts/price/2018/{second}.parquet",
        f"ingests/{second}.json",
        f"ingests/{third}.json",
    ]
    assert found.removed == ()
    assert found.fields == (
        FieldDiff(*REPORTS, "net_income_fy", added=1, removed=0, corrections=1),
        FieldDiff(*PRICE, "close", added=2, removed=0, corrections=0),
    )


def test_the_other_way_round(storage: Store) -> None:
    a = add(storage, close(2, 10.0), REPORTED)
    b = add(storage, close(2, 10.5, late=1), RESTATED)
    forwards, backwards = diff(storage, a, b), diff(storage, b, a)
    assert (backwards.added, backwards.removed) == ((), forwards.added)
    assert [(f.field, f.added, f.removed, f.corrections) for f in backwards.fields] == [
        ("net_income_fy", 0, 1, 0),
        ("close", 0, 1, 0),
    ]


def test_what_counts_as_a_correction(storage: Store) -> None:
    a = add(
        storage,
        *(close(day, 10.0) for day in (2, 3, 4, 5, 8)),
        close(8, 11.0, late=1),
        close(9, None),
        member(None, datetime(2018, 1, 2, 23, tzinfo=UTC)),
    )
    b = add(
        storage,
        close(2, 10.0, late=2),  # the same value again
        close(3, 10.5, late=2),  # another value
        close(3, 10.6, late=3),  # and one more
        close(4, None, late=2),  # withdrawn
        close(5, 10.0, late=2, entity="SYN000002"),  # someone else
        close(8, 10.0, late=2),  # back to the first value, which isn't the newest in `a`
        close(9, None, late=2),  # withdrawn as before
        close(10, 10.0),  # a new day
        member(date(2018, 6, 1), datetime(2018, 6, 1, 23, tzinfo=UTC)),  # left
    )
    counts = {f.field: (f.added, f.corrections) for f in diff(storage, a, b).fields}
    assert counts == {"close": (8, 4), "synth_all": (1, 1)}


def test_a_snapshot_and_itself(storage: Store) -> None:
    a = add(storage, close(2, 10.0))
    found = diff(storage, a[:8], a)
    assert found == SnapshotDiff(a, a, (), (), ())
    assert found.lines()[-1] == "no differences"
    with pytest.raises(SnapshotNotFound):
        diff(storage, a, "0" * 64)


def test_as_text(storage: Store) -> None:
    a = add(storage, close(2, 10.0), REPORTED)
    b = add(storage, close(3, 10.0), RESTATED)
    second = storage.ingests()[1]
    assert diff(storage, a, b).lines() == [
        f"from {a}",
        f"to   {b}",
        "",
        "3 files added, 0 removed",
        f"+ data/facts/fundamental/2017/{second}.parquet",
        f"+ data/facts/price/2018/{second}.parquet",
        f"+ ingests/{second}.json",
        "",
        "dataset            field          added  removed  corrections",
        "facts/fundamental  net_income_fy      1        0            1",
        "facts/price        close              1        0            0",
    ]
