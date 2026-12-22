"""Series as they looked at a moment, before later corrections."""

import tempfile
from collections import Counter
from datetime import date, datetime, timedelta
from pathlib import Path

import pyarrow as pa
import pyarrow.compute as pc
import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from pitstore.errors import UnknownField
from pitstore.interfaces import VIEW_COLUMNS
from pitstore.model import SCHEMA
from pitstore.synthetic import events, generate
from pitstore.testing import ENTITIES, FIRST_DAY, KINDS, MemoryView, kinds, questions, store_rows
from tests.test_asof import Q1, Q2, Q3, SmallSnapshot, at, row


def test_both_ends_are_included_and_later_corrections_left_out(tmp_path: Path) -> None:
    rows = [
        row(Q1, at(5, 1), 1.0),
        row(Q1, at(9, 1), 1.5, ingest=2),
        row(Q2, at(8, 1), 2.0),
        row(Q3, at(11, 1), 3.0),
        row(Q3, at(12, 1), None),
        row(Q2, at(5, 1), 7.0, field="close"),  # nobody asks for this field
        row(Q2, at(5, 1), 8.0, entity="BBB"),  # or for this entity
    ]
    snapshot = SmallSnapshot(tmp_path, pa.Table.from_pylist(rows, SCHEMA))

    def values(asof: datetime, start: date, end: date) -> list[float | None]:
        seen = snapshot.view(asof).history(["AAA"], ["book_equity"], start, end)
        return seen["value"].to_list()

    assert values(at(4, 30), Q1, Q3) == []
    assert values(at(8, 15), Q1, Q3) == [1.0, 2.0]
    assert values(at(11, 15), Q1, Q3) == [1.5, 2.0, 3.0]
    assert values(at(12, 2), Q1, Q3) == [1.5, 2.0, None]
    assert values(at(12, 2), Q2, Q2) == [2.0]
    assert values(at(12, 2), Q1 + timedelta(days=1), Q3 - timedelta(days=1)) == [2.0]
    assert values(at(12, 2), Q3, Q1) == []


def test_a_series_seen_twice_differs_only_at_the_restated_day(tmp_path: Path) -> None:
    [restated] = [event for event in events(7, 20, 4) if event.kind == "restatement"]
    facts = restated.facts
    snapshot = SmallSnapshot(tmp_path, store_rows(generate(7, 20, 4)))

    def series(asof: datetime) -> dict[date, float]:
        seen = snapshot.view(asof).history(
            [restated.entity_id], [facts["field"]], date(2010, 1, 1), date(2019, 12, 31)
        )
        return dict(seen.select("valid_from", "value").iter_rows())

    before = series(facts["new_known_at"] - timedelta(microseconds=1))
    after = series(facts["new_known_at"])
    assert before.keys() == after.keys()
    assert len(before) > 1
    changed = {day: (before[day], after[day]) for day in before if before[day] != after[day]}
    assert changed == {facts["valid_from"]: (facts["first_value"], facts["new_value"])}


def test_empty_answers_and_mistakes(tmp_path: Path) -> None:
    rows = pa.Table.from_pylist([row(Q1, at(5, 1), 1.0)], SCHEMA)
    seen = SmallSnapshot(tmp_path, rows).view(at(6, 1))
    empty = seen.history(["AAA"], ["close"], Q1, Q3)
    assert empty.is_empty()
    assert dict(empty.schema) == dict(VIEW_COLUMNS)
    with pytest.raises(UnknownField):
        seen.history(["AAA"], ["clsoe"], Q1, Q3)
    with pytest.raises(TypeError, match=r"\['AAA'\]"):
        seen.history("AAA", ["book_equity"], Q1, Q3)
    with pytest.raises(TypeError, match=r"\['book_equity'\]"):
        seen.history(["AAA"], "book_equity", Q1, Q3)


def test_equals_the_slow_view_on_random_rows() -> None:
    found: Counter[str] = Counter()
    fields = ("close", "book_equity", "split", "dividend")
    days = st.integers(-1, 6).map(lambda day: FIRST_DAY + timedelta(days=day))
    ranges = st.tuples(days, days).map(sorted)

    @settings(max_examples=500, deadline=None)
    @given(questions(), ranges)
    def compare(question: tuple[pa.Table, datetime], days: list[date]) -> None:
        rows, asof = question
        start, end = days
        starts = rows["valid_from"]
        inside = pc.and_(pc.greater_equal(starts, start), pc.less_equal(starts, end))
        asked = pc.is_in(rows["field"], pa.array(fields))
        found.update(kinds(rows.filter(pc.and_(inside, asked)), asof))
        with tempfile.TemporaryDirectory() as folder:
            got = SmallSnapshot(Path(folder), rows).view(asof).history(ENTITIES, fields, start, end)
        wanted = MemoryView(rows, asof).history(ENTITIES, fields, start, end)
        assert got.schema == wanted.schema
        assert got.rows() == wanted.rows()

    compare()
    assert set(found) == set(KINDS)
    assert min(found.values()) >= 10, found
