"""Values that were computed from a snapshot, kept beside it."""

from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path

import polars as pl
import pyarrow as pa
import pytest

from pitstore.errors import InvalidPath
from pitstore.features import evaluate
from pitstore.query import SnapshotView
from pitstore.storage import DamagedStore, Store
from pitstore.synthetic import generate
from tests.test_storage_s3 import BACKENDS, Place, a_place, contents, open_at

KEY, OTHER = "ab" * 32, "cd" * 32
PATH = f"derived/ret_21d/{KEY}.parquet"
VALUES = pa.table({"entity_id": ["B", "A", "C"], "value": [0.1, None, -2.5]})


@pytest.fixture(params=BACKENDS)
def place(request: pytest.FixtureRequest, tmp_path: Path) -> Iterator[Place]:
    with a_place(request.param, tmp_path) as found:
        yield found


@pytest.fixture
def storage(place: Place) -> Store:
    return open_at(place)


def test_values_come_back_sorted(place: Place, storage: Store) -> None:
    storage.put_derived("ret_21d", KEY, VALUES)
    assert list(contents(place)) == [PATH]
    found = storage.get_derived("ret_21d", KEY)
    assert found is not None
    assert found.to_pydict() == {"entity_id": ["A", "B", "C"], "value": [None, 0.1, -2.5]}


def test_what_is_not_there_is_none(storage: Store) -> None:
    assert storage.get_derived("ret_21d", KEY) is None
    storage.put_derived("ret_21d", KEY, VALUES)
    assert storage.get_derived("ret_21d", OTHER) is None
    assert storage.get_derived("ret_1d", KEY) is None


def test_no_values_are_not_the_same_as_nothing(storage: Store) -> None:
    storage.put_derived("ret_21d", KEY, VALUES.slice(0, 0))
    found = storage.get_derived("ret_21d", KEY)
    assert found is not None
    assert (found.num_rows, found.column_names) == (0, ["entity_id", "value"])


def test_the_same_values_again_change_nothing(place: Place, storage: Store) -> None:
    storage.put_derived("ret_21d", KEY, VALUES)
    before = contents(place)
    storage.put_derived("ret_21d", KEY, VALUES.take(pa.array([2, 0, 1])))
    assert contents(place) == before


def test_other_values_under_one_key_are_refused(place: Place, storage: Store) -> None:
    """The key stands for everything the values depend on, so one of the two is wrong."""
    storage.put_derived("ret_21d", KEY, VALUES)
    before = contents(place)
    with pytest.raises(DamagedStore, match=PATH):
        storage.put_derived("ret_21d", KEY, VALUES.slice(1))
    assert contents(place) == before


def test_a_damaged_file_is_named(place: Place, storage: Store) -> None:
    storage.put_derived("ret_21d", KEY, VALUES)
    (place / PATH).write_bytes((place / PATH).read_bytes()[:-9])
    with pytest.raises(DamagedStore, match=PATH):
        storage.get_derived("ret_21d", KEY)


@pytest.mark.parametrize(
    ("feature", "key"),
    [
        ("../data", KEY),
        ("Ret", KEY),
        ("", KEY),
        ("a/b", KEY),
        ("ret_21d", "ab"),
        ("ret_21d", KEY.upper()),
        ("ret_21d", KEY + "\n"),
        ("ret_21d", "../" + KEY[3:]),
    ],
)
def test_names_that_do_not_fit(place: Place, storage: Store, feature: str, key: str) -> None:
    with pytest.raises(InvalidPath):
        storage.put_derived(feature, key, VALUES)
    with pytest.raises(InvalidPath):
        storage.get_derived(feature, key)
    assert contents(place) == {}


def test_snapshots_do_not_notice(place: Place, storage: Store) -> None:
    storage.append("synthetic", generate(seed=7, entities=2, years=2))
    snapshot = storage.build()
    before = contents(place)
    storage.put_derived("ret_21d", KEY, VALUES)
    assert storage.build() == storage.build(full=True) == snapshot
    assert storage.verify(snapshot) == []
    assert storage.snapshots() == [snapshot]
    after = contents(place)
    del after[PATH]
    assert after == before


def test_a_stored_feature_is_the_computed_one(storage: Store) -> None:
    storage.append("synthetic", generate(seed=7, entities=3, years=2))
    view = SnapshotView(storage, storage.build(), datetime(2019, 6, 28, 22, tzinfo=UTC))
    fresh = evaluate(["ret_21d", "vol_63d"], view, ["SYN000001", "SYN000002", "SYN000003"])
    assert fresh["ret_21d"].null_count() < fresh.height
    storage.put_derived("ret_21d", KEY, fresh.to_arrow())
    stored = pl.DataFrame(storage.get_derived("ret_21d", KEY))
    assert stored.schema == fresh.schema
    assert stored.equals(fresh)
    for name in ("ret_21d", "vol_63d"):  # `equals` takes 0.0 and -0.0 for the same
        assert stored[name].to_numpy().tobytes() == fresh[name].to_numpy().tobytes()
