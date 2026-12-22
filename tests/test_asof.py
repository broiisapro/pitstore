"""The view of a snapshot: never the future, always the newest correction."""

import hashlib
import tempfile
from collections import Counter
from collections.abc import Callable
from datetime import UTC, date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import pyarrow as pa
import pyarrow.compute as pc
import pyarrow.dataset as ds
import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from pitstore.errors import NaiveTime, NotAList, UnknownField
from pitstore.interfaces import ACTION_COLUMNS, VIEW_COLUMNS
from pitstore.layout import data_path, partitions
from pitstore.manifest import FileEntry, Manifest
from pitstore.model import SCHEMA, validate
from pitstore.parquet import write_table
from pitstore.policies import new_york_day
from pitstore.query import SnapshotView, connect
from pitstore.query import view as view_module
from pitstore.testing import ENTITIES, KINDS, MemoryView, kinds, questions

FACTS = ("close", "book_equity")
ACTIONS = ("split", "dividend")
Q1, Q2, Q3 = date(2018, 1, 1), date(2018, 4, 1), date(2018, 7, 1)
CONNECTION = connect(threads=2)  # plenty for a few rows


class SmallSnapshot:
    """Rows in the files a store would make of them, one per group, year and ingest."""

    def __init__(self, root: Path, rows: pa.Table) -> None:
        validate(rows)
        self._root = root
        entries = []
        for ingest_id in pc.unique(rows["ingest_id"]).to_pylist():
            ingested = rows.filter(pc.equal(rows["ingest_id"], ingest_id))
            for (dataset, group), year, part in partitions(ingested):
                path = data_path(dataset, group, year, ingest_id)
                content = write_table(part)
                (root / path).parent.mkdir(parents=True, exist_ok=True)
                (root / path).write_bytes(content)
                digest = hashlib.sha256(content).hexdigest()
                entries.append(FileEntry(path, digest, part.num_rows))
        self._manifest = Manifest(entries)
        self.snapshot_id = self._manifest.snapshot_id
        self._opened: dict[str, ds.Dataset] = {}

    def dataset(self, snapshot: str, dataset: str, group: str) -> ds.Dataset:
        assert snapshot == self.snapshot_id
        folder = f"data/{dataset}/{group}/"
        if folder not in self._opened:
            paths = [entry.path for entry in self._manifest.files if entry.path.startswith(folder)]
            files = [str(self._root / path) for path in paths]
            self._opened[folder] = ds.dataset(files, SCHEMA, format="parquet")
        return self._opened[folder]

    def view(self, asof: datetime) -> SnapshotView:
        return SnapshotView(self, self.snapshot_id, asof, CONNECTION)


View = Callable[..., SnapshotView]


@pytest.fixture
def view(tmp_path: Path) -> View:
    def make(asof: datetime, *rows: dict[str, Any]) -> SnapshotView:
        return SmallSnapshot(tmp_path, pa.Table.from_pylist(list(rows), SCHEMA)).view(asof)

    return make


def at(month: int, day: int, hour: int = 0) -> datetime:
    return datetime(2018, month, day, hour, tzinfo=UTC)


def row(
    valid_from: date,
    known_at: datetime,
    value: float | None,
    *,
    entity: str = "AAA",
    field: str = "book_equity",
    valid_to: date | None = None,
    ingest: int = 1,
) -> dict[str, Any]:
    return {
        "entity_id": entity,
        "field": field,
        "value": value,
        "valid_from": valid_from,
        "valid_to": valid_to,
        "known_at": known_at,
        "source": "synthetic",
        "ingest_id": f"{ingest:06d}-synthetic-00000000",
    }


def test_restatement_after_asof_not_visible(view: View) -> None:
    rows = [row(Q1, at(5, 1), 100.0), row(Q1, at(9, 1), 80.0, ingest=2)]
    before = view(at(8, 31), *rows).latest(["AAA"], ["book_equity"])
    after = view(at(9, 1), *rows).latest(["AAA"], ["book_equity"])
    assert before.rows() == [("AAA", "book_equity", 100.0, Q1, None, at(5, 1))]
    assert after.rows() == [("AAA", "book_equity", 80.0, Q1, None, at(9, 1))]


def test_a_late_correction_of_an_old_period_does_not_beat_a_newer_period(view: View) -> None:
    rows = [row(Q1, at(5, 1), 1.0), row(Q2, at(8, 1), 2.0), row(Q1, at(9, 1), 3.0)]
    assert view(at(10, 1), *rows).latest(["AAA"], ["book_equity"])["value"].to_list() == [2.0]


def test_the_last_ingest_wins_a_tie(view: View) -> None:
    rows = [row(Q1, at(5, 1), float(ingest), ingest=ingest) for ingest in (2, 10, 1)]
    assert view(at(6, 1), *rows).latest(["AAA"], ["book_equity"])["value"].to_list() == [10.0]


def test_an_answer_can_be_years_old(view: View) -> None:
    old, older = date(2012, 1, 1), date(2011, 1, 1)
    rows = [
        row(older, datetime(2012, 5, 1, tzinfo=UTC), 1.0),
        row(old, datetime(2012, 5, 1, tzinfo=UTC), 2.0),
        row(Q1, at(5, 1), 3.0),
        row(old, datetime(2012, 5, 1, tzinfo=UTC), 4.0, entity="BBB"),
        row(Q1, at(5, 1), 5.0, field="shares_outstanding", entity="BBB"),
        row(old, at(5, 1), 6.0, field="shares_outstanding", entity="BBB"),
    ]
    fields = ["book_equity", "shares_outstanding"]

    def seen(asof: datetime) -> list[Any]:
        frame = view(asof, *rows).latest(["AAA", "BBB"], fields)
        return [tuple(found) for found in frame.select("entity_id", "value").iter_rows()]

    # On 30 April the row of 1 January 2018 is there, but nobody knows it yet.
    assert seen(at(4, 30)) == [("AAA", 2.0), ("BBB", 4.0)]
    assert seen(at(5, 1)) == [("AAA", 3.0), ("BBB", 4.0), ("BBB", 5.0)]
    assert seen(datetime(1, 6, 1, tzinfo=UTC)) == []


def test_a_withdrawn_value_is_null_and_not_the_older_one(view: View) -> None:
    rows = [row(Q1, at(5, 1), 1.0), row(Q2, at(8, 1), 2.0), row(Q2, at(9, 1), None)]
    assert view(at(8, 15), *rows).latest(["AAA"], ["book_equity"])["value"].to_list() == [2.0]
    assert view(at(9, 15), *rows).latest(["AAA"], ["book_equity"])["value"].to_list() == [None]


def test_known_exactly_at_asof_counts_in_any_time_zone(view: View) -> None:
    value = row(Q1, at(5, 1, 12), 1.0)
    noon = datetime(2018, 5, 1, 7, tzinfo=timezone(timedelta(hours=-5)))
    assert view(noon, value).asof == at(5, 1, 12)
    assert view(noon, value).latest(["AAA"], ["book_equity"]).height == 1
    just_before = noon - timedelta(microseconds=1)
    assert view(just_before, value).latest(["AAA"], ["book_equity"]).height == 0


def test_lookback_counts_days_before_the_day_in_new_york(view: View) -> None:
    value = row(date(2018, 6, 1), at(6, 1, 22), 1.0)

    def seen(asof: datetime, lookback: int | None) -> list[Any]:
        frame = view(asof, value).latest(["AAA"], ["book_equity"], lookback=lookback)
        return frame["value"].to_list()

    # 03:00 UTC on 12 June is still 11 June in New York: ten days after the first.
    assert seen(at(6, 12, 3), 10) == [1.0]
    assert seen(at(6, 12, 3), 9) == [None]
    assert seen(at(6, 12, 4), 10) == [None]
    assert seen(at(6, 12, 4), None) == [1.0]
    assert seen(at(6, 12, 4), 10**9) == [1.0]
    with pytest.raises(ValueError, match="lookback"):
        seen(at(6, 12), -1)


def test_actions_leave_out_what_was_called_off(view: View) -> None:
    rows = [
        row(Q3, at(5, 1), 2.0, field="split"),
        row(Q3, at(6, 1), 3.0, field="split"),
        row(Q3, at(5, 1), 0.5, field="dividend"),
        row(Q3, at(7, 1), None, field="dividend"),
        row(Q2, at(5, 1), 9.0),
    ]
    early = view(at(5, 2), *rows).actions(["AAA"])
    assert early.rows() == [
        ("AAA", "dividend", 0.5, Q3, at(5, 1)),
        ("AAA", "split", 2.0, Q3, at(5, 1)),
    ]
    assert view(at(7, 2), *rows).actions(["AAA"]).rows() == [("AAA", "split", 3.0, Q3, at(6, 1))]


def test_fields_from_several_groups_come_back_in_one_sorted_frame(view: View) -> None:
    rows = [
        row(Q1, at(5, 1), 1.0, entity="BBB"),
        row(Q1, at(5, 1), 2.0, field="close"),
        row(Q1, at(5, 1), 3.0),
        row(Q1, at(5, 1), 4.0, field="fx_usdcad", entity="USDCAD"),
        row(Q1, at(5, 1), 5.0, field="volume"),  # nobody asks for this field
        row(Q1, at(5, 1), 6.0, entity="CCC"),  # or for this entity
    ]
    frame = view(at(6, 1), *rows).latest(
        ["USDCAD", "BBB", "AAA", "BBB"], ["fx_usdcad", "close", "book_equity", "close"]
    )
    assert frame["value"].to_list() == [3.0, 2.0, 1.0, 4.0]


def test_empty_answers_have_the_right_columns(view: View) -> None:
    seen = view(at(6, 1), row(Q1, at(5, 1), 1.0))
    for frame in (
        seen.latest([], []),
        seen.latest([], ["close"]),
        seen.latest(["ZZZ"], ["book_equity"]),
        seen.latest(["AAA"], ["volume"]),  # nothing was ever stored in this group
    ):
        assert frame.is_empty()
        assert dict(frame.schema) == dict(VIEW_COLUMNS)
    for frame in (seen.actions([]), seen.actions(["AAA"])):
        assert frame.is_empty()
        assert dict(frame.schema) == dict(ACTION_COLUMNS)


def test_mistakes_are_refused(view: View) -> None:
    with pytest.raises(UnknownField):
        view(at(6, 1)).latest(["AAA"], ["clsoe"])
    with pytest.raises(NaiveTime):
        view(datetime(2018, 6, 1))  # noqa: DTZ001


def test_a_single_string_is_not_a_list(view: View) -> None:
    seen = view(at(6, 1), row(Q1, at(5, 1), 1.0))
    with pytest.raises(NotAList):
        seen.latest("AAA", ["book_equity"])
    with pytest.raises(NotAList):
        seen.latest(["AAA"], "book_equity")
    with pytest.raises(NotAList):
        seen.actions("AAA")


@settings(deadline=None)
@given(questions())
def test_property_no_known_at_after_asof(question: tuple[pa.Table, datetime]) -> None:
    rows, asof = question
    with tempfile.TemporaryDirectory() as folder:
        seen = SmallSnapshot(Path(folder), rows).view(asof)
        frames = [seen.latest(ENTITIES, FACTS + ACTIONS), seen.actions(ENTITIES)]
    for frame in frames:
        assert all(known_at <= asof for known_at in frame["known_at"])


def test_equals_the_slow_view_on_random_rows() -> None:
    found = {FACTS: Counter[str](), ACTIONS: Counter[str]()}
    older: Counter[bool] = Counter()
    lookbacks = st.one_of(st.none(), st.integers(0, 40))

    @settings(max_examples=500, deadline=None)
    @given(questions(), lookbacks, st.integers(0, 10))
    def compare(question: tuple[pa.Table, datetime], lookback: int | None, recent: int) -> None:
        rows, asof = question
        patch.setattr(view_module, "RECENT_DAYS", recent)
        for fields, counter in found.items():
            chosen = rows.filter(pc.is_in(rows["field"], pa.array(fields, pa.string())))
            counter.update(kinds(chosen, asof))
        slow = MemoryView(rows, asof)
        with tempfile.TemporaryDirectory() as folder:
            fast = SmallSnapshot(Path(folder), rows).view(asof)
            fields = (*FACTS, *ACTIONS, "synth_all")
            wanted = slow.latest(ENTITIES, fields, lookback=lookback)
            got = fast.latest(ENTITIES, fields, lookback=lookback)
            assert got.schema == wanted.schema
            assert got.rows() == wanted.rows()
            since = new_york_day(asof) - timedelta(days=recent)
            older.update({day < since for day in wanted["valid_from"]})
            assert fast.actions(ENTITIES).schema == slow.actions(ENTITIES).schema
            assert fast.actions(ENTITIES).rows() == slow.actions(ENTITIES).rows()

    with pytest.MonkeyPatch.context() as patch:
        compare()
    # Both looks have to give answers: the one at recent rows and the one at older rows.
    assert min(older[True], older[False]) >= 50, older
    # Agreeing proves nothing unless every kind of trouble came up, for facts and for actions.
    for counter in found.values():
        assert set(counter) == set(KINDS)
        assert min(counter.values()) >= 10, counter
