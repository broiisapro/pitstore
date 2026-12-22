"""Who belonged to a universe, as far as anyone knew."""

import tempfile
from collections import Counter
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any

import pyarrow as pa
import pyarrow.compute as pc
import pytest
from hypothesis import given, settings

from pitstore.errors import UnknownField
from pitstore.model import SCHEMA
from pitstore.synthetic import events, generate
from pitstore.testing import KINDS, MemoryView, kinds, questions, store_rows
from tests.test_asof import Q1, Q2, Q3, SmallSnapshot, at, row


def test_delisted_entity_present_before_delisting(tmp_path: Path) -> None:
    [delisting] = [event for event in events(7, 20, 3) if event.kind == "delisting"]
    gone, facts = delisting.entity_id, delisting.facts
    snapshot = SmallSnapshot(tmp_path, store_rows(generate(7, 20, 3)))

    def members(asof: datetime) -> list[str]:
        return snapshot.view(asof).members("synth_all")

    long_before = members(facts["known_at"] - timedelta(days=200))
    announced = members(facts["known_at"])
    # Five hours into the day in UTC is midnight in New York, in winter.
    left = datetime.combine(facts["left_on"], datetime.min.time(), facts["known_at"].tzinfo)
    last_moment = members(left + timedelta(hours=5, microseconds=-1))
    after = members(left + timedelta(hours=5))
    assert len(long_before) == 20
    assert gone in long_before
    assert long_before == announced == last_moment
    assert after == [entity for entity in long_before if entity != gone]


def membership(
    entity: str, start: date, end: date | None, known: datetime, value: float | None = 1.0
) -> dict[str, Any]:
    return row(start, known, value, entity=entity, field="synth_all", valid_to=end)


def test_members_on_the_day_in_new_york(tmp_path: Path) -> None:
    rows = [
        membership("STAYS", Q1, None, at(1, 1)),
        membership("LEAVES", Q1, None, at(1, 1)),
        membership("LEAVES", Q1, Q3, at(6, 1)),
        membership("SURPRISE", Q1, None, at(1, 1)),
        membership("SURPRISE", Q1, Q2, at(6, 1)),  # known two months after it left
        membership("BACK", Q1, Q2, at(1, 1)),
        membership("BACK", Q3, None, at(6, 1)),
        membership("LATE", Q1, None, at(12, 1)),
        membership("NEVER", Q1, None, at(1, 1)),
        membership("NEVER", Q1, None, at(2, 1), None),
        {**membership("OTHER", Q1, None, at(1, 1)), "field": "us_large"},
    ]
    snapshot = SmallSnapshot(tmp_path, pa.Table.from_pylist(rows, SCHEMA))

    def members(asof: datetime) -> list[str]:
        return snapshot.view(asof).members("synth_all")

    assert members(at(1, 15)) == ["BACK", "LEAVES", "NEVER", "STAYS", "SURPRISE"]
    assert members(at(5, 1)) == ["LEAVES", "STAYS", "SURPRISE"]
    assert members(at(6, 1)) == ["LEAVES", "STAYS"]
    # The last day of June in New York ends at 04:00 UTC on 1 July.
    assert members(at(7, 1, 3)) == ["LEAVES", "STAYS"]
    assert members(at(7, 1, 4)) == ["BACK", "STAYS"]
    assert members(at(12, 2)) == ["BACK", "LATE", "STAYS"]


def test_an_unknown_universe_is_refused(tmp_path: Path) -> None:
    empty = SmallSnapshot(tmp_path, SCHEMA.empty_table()).view(at(6, 1))
    assert empty.members("synth_all") == []
    for name in ("synth_al", "close"):
        with pytest.raises(UnknownField, match=name):
            empty.members(name)


def test_equals_the_slow_view_on_random_rows() -> None:
    found: Counter[str] = Counter()

    @settings(max_examples=500, deadline=None)
    @given(questions())
    def compare(question: tuple[pa.Table, datetime]) -> None:
        rows, asof = question
        rows = rows.filter(pc.equal(rows["field"], "synth_all"))
        found.update(kinds(rows, asof))
        spans = Counter(row["entity_id"] for row in rows.to_pylist() if row["valid_to"])
        slow = MemoryView(rows, asof).members("synth_all")
        known = {row["entity_id"] for row in rows.to_pylist() if row["known_at"] <= asof}
        found["known but not a member"] += bool(known - set(slow))
        found["member with a last day"] += any(spans[entity] for entity in slow)
        with tempfile.TemporaryDirectory() as folder:
            assert SmallSnapshot(Path(folder), rows).view(asof).members("synth_all") == slow

    compare()
    assert set(found) == {*KINDS, "known but not a member", "member with a last day"}
    assert min(found.values()) >= 10, found
