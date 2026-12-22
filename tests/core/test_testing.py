"""The slow view, checked by hand against every line of the as-of rule."""

from collections import Counter
from collections.abc import Callable
from datetime import UTC, date, datetime, timedelta
from typing import Any

import pyarrow as pa
import pytest
from hypothesis import given, settings

from pitstore.errors import InvalidRows, NaiveTime, NotAList, UnknownField
from pitstore.interfaces import ACTION_COLUMNS, VIEW_COLUMNS
from pitstore.model import SCHEMA, validate
from pitstore.testing import KINDS, MemoryView, kinds, questions, store_rows

Q1, Q2, Q3 = date(2018, 1, 1), date(2018, 4, 1), date(2018, 7, 1)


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


def view(asof: datetime, *rows: dict[str, Any]) -> MemoryView:
    return MemoryView(pa.Table.from_pylist(list(rows), SCHEMA), asof)


def latest(asof: datetime, *rows: dict[str, Any], lookback: int | None = None) -> list[Any]:
    frame = view(asof, *rows).latest(["AAA"], ["book_equity"], lookback=lookback)
    return frame["value"].to_list()


def test_latest_takes_the_newest_period_then_the_newest_correction() -> None:
    first = row(Q1, at(5, 1), 1.0)
    newer = row(Q2, at(8, 1), 2.0)
    correction = row(Q1, at(9, 1), 3.0)  # known last, but about an older period
    corrected = row(Q2, at(10, 1), 4.0)
    rows = [corrected, first, correction, newer]
    assert latest(at(4, 30), *rows) == []
    assert latest(at(5, 2), *rows) == [1.0]
    assert latest(at(8, 2), *rows) == [2.0]
    assert latest(at(9, 2), *rows) == [2.0]
    assert latest(at(10, 2), *rows) == [4.0]


def test_the_last_ingest_wins_a_tie() -> None:
    rows = [row(Q1, at(5, 1), 2.0, ingest=2), row(Q1, at(5, 1), 1.0, ingest=1)]
    assert latest(at(6, 1), *rows) == [2.0]
    assert latest(at(6, 1), *reversed(rows)) == [2.0]


def test_known_exactly_at_asof_counts() -> None:
    assert latest(at(5, 1, 12), row(Q1, at(5, 1, 12), 1.0)) == [1.0]
    assert latest(at(5, 1, 12) - timedelta(microseconds=1), row(Q1, at(5, 1, 12), 1.0)) == []


def test_a_withdrawn_value_is_null_and_not_the_older_one() -> None:
    rows = [row(Q1, at(5, 1), 1.0), row(Q2, at(8, 1), 2.0), row(Q2, at(9, 1), None)]
    assert latest(at(8, 15), *rows) == [2.0]
    assert latest(at(9, 15), *rows) == [None]


def test_lookback_counts_days_before_the_day_in_new_york() -> None:
    value = row(date(2018, 6, 1), at(6, 1, 22), 1.0)
    # 03:00 UTC on 12 June is still 11 June in New York: ten days after the first.
    assert latest(at(6, 12, 3), value, lookback=10) == [1.0]
    assert latest(at(6, 12, 3), value, lookback=9) == [None]
    assert latest(at(6, 12, 4), value, lookback=10) == [None]
    assert latest(at(6, 12, 4), value, lookback=None) == [1.0]
    with pytest.raises(ValueError, match="lookback"):
        latest(at(6, 12), value, lookback=-1)


def test_history_has_one_row_per_period_and_both_ends() -> None:
    rows = [
        row(Q1, at(5, 1), 1.0),
        row(Q1, at(9, 1), 1.5),
        row(Q2, at(8, 1), 2.0),
        row(Q3, at(11, 1), 3.0),
    ]

    def values(asof: datetime, start: date, end: date) -> list[Any]:
        return view(asof, *rows).history(["AAA"], ["book_equity"], start, end)["value"].to_list()

    assert values(at(8, 15), Q1, Q3) == [1.0, 2.0]
    assert values(at(12, 1), Q1, Q3) == [1.5, 2.0, 3.0]
    assert values(at(12, 1), Q2, Q3) == [2.0, 3.0]
    assert values(at(12, 1), Q1, Q2) == [1.5, 2.0]
    assert values(at(12, 1), Q3, Q1) == []


def test_members_on_the_day_in_new_york() -> None:
    def rows(entity: str, *spans: tuple[date, date | None, datetime]) -> list[dict[str, Any]]:
        return [
            row(start, known, 1.0, entity=entity, field="synth_all", valid_to=end)
            for start, end, known in spans
        ]

    everything = [
        *rows("STAYS", (Q1, None, at(1, 1))),
        *rows("LEAVES", (Q1, None, at(1, 1)), (Q1, Q3, at(6, 1))),
        *rows("BACK", (Q1, Q2, at(1, 1)), (Q3, None, at(6, 1))),
        *rows("LATE", (Q1, None, at(12, 1))),
        row(Q1, at(1, 1), 1.0, entity="NEVER", field="synth_all"),
        row(Q1, at(2, 1), None, entity="NEVER", field="synth_all"),
    ]

    def members(asof: datetime) -> list[str]:
        return view(asof, *everything).members("synth_all")

    assert members(at(1, 15)) == ["BACK", "LEAVES", "NEVER", "STAYS"]
    assert members(at(5, 1)) == ["LEAVES", "STAYS"]
    # The last day of June in New York ends at 04:00 UTC on 1 July.
    assert members(at(7, 1, 3)) == ["LEAVES", "STAYS"]
    assert members(at(7, 1, 4)) == ["BACK", "STAYS"]
    assert members(at(12, 2)) == ["BACK", "LATE", "STAYS"]


def test_actions_leave_out_what_was_called_off() -> None:
    rows = [
        row(Q3, at(5, 1), 2.0, field="split"),
        row(Q3, at(6, 1), 3.0, field="split"),
        row(Q3, at(5, 1), 0.5, field="dividend"),
        row(Q3, at(7, 1), None, field="dividend"),
        row(Q2, at(5, 1), 9.0),
    ]
    early = view(at(5, 2), *rows).actions(["AAA"])
    assert early.columns == list(ACTION_COLUMNS)
    assert early.rows() == [
        ("AAA", "dividend", 0.5, Q3, at(5, 1)),
        ("AAA", "split", 2.0, Q3, at(5, 1)),
    ]
    assert view(at(7, 2), *rows).actions(["AAA"]).rows() == [("AAA", "split", 3.0, Q3, at(6, 1))]


def test_results_are_sorted_and_typed_even_when_empty() -> None:
    rows = [
        row(Q1, at(5, 1), 1.0, entity="BBB"),
        row(Q1, at(5, 1), 2.0, field="shares_outstanding"),
        row(Q1, at(5, 1), 3.0),
    ]
    seen = view(at(6, 1), *rows)
    wanted = (["BBB", "AAA", "BBB"], ["shares_outstanding", "book_equity"])
    assert seen.latest(*wanted)["value"].to_list() == [3.0, 2.0, 1.0]
    for frame in (seen.latest([], []), seen.history(["ZZZ"], ["close"], Q1, Q3)):
        assert frame.is_empty()
        assert dict(frame.schema) == dict(VIEW_COLUMNS)
    assert dict(seen.actions([]).schema) == dict(ACTION_COLUMNS)


def test_mistakes_are_refused() -> None:
    seen = view(at(6, 1))
    with pytest.raises(UnknownField):
        seen.latest(["AAA"], ["clsoe"])
    with pytest.raises(UnknownField):
        seen.history(["AAA"], ["clsoe"], Q1, Q2)
    with pytest.raises(UnknownField):
        seen.members("close")
    ask: list[Callable[[], object]] = [
        lambda: seen.latest("AAA", ["close"]),
        lambda: seen.latest(["AAA"], "close"),
        lambda: seen.history("AAA", ["close"], Q1, Q2),
        lambda: seen.actions("AAA"),
    ]
    for question in ask:
        with pytest.raises(NotAList, match="list"):
            question()
    with pytest.raises(NaiveTime):
        view(datetime(2018, 6, 1))  # noqa: DTZ001
    with pytest.raises(InvalidRows):
        view(at(6, 1), row(Q1, at(5, 1), float("nan")))


@given(questions())
def test_random_rows_are_valid_and_never_from_the_future(question: tuple[pa.Table, Any]) -> None:
    table, asof = question
    validate(table)
    seen = MemoryView(table, asof)
    entities = table["entity_id"].to_pylist()
    fields = ["close", "book_equity"]
    for frame in (
        seen.latest(entities, fields),
        seen.history(entities, fields, date(2000, 1, 1), date(2030, 1, 1)),
        seen.actions(entities),
    ):
        assert all(known <= asof for known in frame["known_at"])


def test_every_kind_of_trouble_turns_up() -> None:
    found: Counter[str] = Counter()

    @settings(max_examples=200, derandomize=True)
    @given(questions())
    def count(question: tuple[pa.Table, datetime]) -> None:
        found.update(kinds(*question))

    count()
    assert set(found) == set(KINDS)
    assert min(found.values()) >= 10, found


def test_store_rows_adds_an_ingest_id() -> None:
    bare = pa.Table.from_pylist([row(Q1, at(5, 1), 1.0)], SCHEMA).drop_columns(["ingest_id"])
    stored = store_rows(bare, number=3)
    validate(stored)
    assert stored["ingest_id"][0].as_py().startswith("000003-synthetic-")
