"""A slow store that is obviously right, and random rows to compare it with a fast one.

`questions` needs Hypothesis, which is only installed for development.
"""

from collections.abc import Callable, Iterable, Mapping, Sequence
from datetime import UTC, date, datetime, time, timedelta
from typing import TYPE_CHECKING, Any

import polars as pl
import pyarrow as pa

from pitstore.errors import UnknownField
from pitstore.interfaces import ACTION_COLUMNS, VIEW_COLUMNS, as_names
from pitstore.layout import make_ingest_id
from pitstore.model import SCHEMA, UNIVERSES, group_of, validate
from pitstore.parquet import rows_digest
from pitstore.policies import new_york_day, to_utc

if TYPE_CHECKING:
    from hypothesis.strategies import DrawFn, SearchStrategy

Row = dict[str, Any]


class MemoryView:
    """`AsOfView` over a list of rows: plain loops that follow the as-of rule word by word."""

    def __init__(self, rows: pa.Table, asof: datetime, snapshot_id: str = "memory") -> None:
        validate(rows)
        self._asof = to_utc(asof)
        self._snapshot_id = snapshot_id
        self._known: list[Row] = [row for row in rows.to_pylist() if row["known_at"] <= self._asof]

    @property
    def asof(self) -> datetime:
        return self._asof

    @property
    def snapshot_id(self) -> str:
        return self._snapshot_id

    def latest(
        self, entities: Sequence[str], fields: Sequence[str], *, lookback: int | None = None
    ) -> pl.DataFrame:
        if lookback is not None and lookback < 0:
            raise ValueError(f"lookback is a number of days, not {lookback}")
        best: dict[tuple[str, str], Row] = {}
        for row in self._rows(entities, fields):
            key = (row["entity_id"], row["field"])
            if key not in best or _newness(row) > _newness(best[key]):
                best[key] = row
        today = new_york_day(self._asof)
        answer = []
        for row in best.values():
            if lookback is not None and (today - row["valid_from"]).days > lookback:
                row = row | {"value": None}
            answer.append(row)
        return _frame(answer)

    def history(
        self, entities: Sequence[str], fields: Sequence[str], start: date, end: date
    ) -> pl.DataFrame:
        rows = self._rows(entities, fields)
        return _frame(_newest_per_day(row for row in rows if start <= row["valid_from"] <= end))

    def actions(self, entities: Sequence[str]) -> pl.DataFrame:
        answer = []
        for row in _newest_per_day(self._rows(entities, ["split", "dividend"])):
            if row["value"] is not None:
                answer.append(
                    {
                        "entity_id": row["entity_id"],
                        "kind": row["field"],
                        "value": row["value"],
                        "ex_date": row["valid_from"],
                        "known_at": row["known_at"],
                    }
                )
        answer.sort(key=lambda row: (row["entity_id"], row["kind"], row["ex_date"]))
        return pl.DataFrame(answer, schema=dict(ACTION_COLUMNS))

    def members(self, universe: str) -> list[str]:
        if universe not in UNIVERSES:
            raise UnknownField(f"unknown universe {universe!r}")
        today = new_york_day(self._asof)
        found = set()
        for row in _newest_per_day(row for row in self._known if row["field"] == universe):
            withdrawn = row["value"] is None
            started = row["valid_from"] <= today
            ended = row["valid_to"] is not None and row["valid_to"] <= today
            if started and not ended and not withdrawn:
                found.add(row["entity_id"])
        return sorted(found)

    def _rows(self, entities: Sequence[str], fields: Sequence[str]) -> list[Row]:
        chosen, asked = as_names(entities), as_names(fields)
        for field in asked:
            group_of(field)
        return [row for row in self._known if row["entity_id"] in chosen and row["field"] in asked]


def _newness(row: Row) -> tuple[date, datetime, str]:
    return row["valid_from"], row["known_at"], row["ingest_id"]


def _newest_per_day(rows: Iterable[Row]) -> list[Row]:
    """For each entity, field and `valid_from`, the row that was known last."""
    best: dict[tuple[str, str, date], Row] = {}
    for row in rows:
        key = (row["entity_id"], row["field"], row["valid_from"])
        if key not in best or _newness(row) > _newness(best[key]):
            best[key] = row
    return list(best.values())


def _frame(rows: list[Row]) -> pl.DataFrame:
    rows = sorted(rows, key=lambda row: (row["entity_id"], row["field"], row["valid_from"]))
    return pl.DataFrame(
        [{name: row[name] for name in VIEW_COLUMNS} for row in rows], schema=dict(VIEW_COLUMNS)
    )


def store_rows(rows: pa.Table, number: int = 1) -> pa.Table:
    """Rows from one source with the `ingest_id` a store would give them."""
    source = rows["source"][0].as_py()
    ingest_id = make_ingest_id(number, source, rows_digest(rows))
    return rows.append_column("ingest_id", pa.array([ingest_id] * rows.num_rows, pa.string()))


ENTITIES = ("AAA", "BBB", "CCC")
FIRST_DAY = date(2018, 3, 8)  # the clocks in New York change on 11 March
_DAYS = 6
_FACTS = ("close", "book_equity")
_EARLY = ("split", "dividend", "synth_all")


def kinds(rows: pa.Table, asof: datetime) -> set[str]:
    """Which kinds of trouble are in these rows. Random tests should meet every one."""
    found = set()
    groups: dict[tuple[str, str, date], list[Row]] = {}
    for row in rows.to_pylist():
        groups.setdefault((row["entity_id"], row["field"], row["valid_from"]), []).append(row)
        if row["known_at"] == asof:
            found.add("known exactly at asof")
    for group in groups.values():
        known = [row for row in group if row["known_at"] <= asof]
        for name, applies in KINDS.items():
            if applies(group, known):
                found.add(name)
    return found


KINDS: Mapping[str, Callable[[list[Row], list[Row]], bool]] = {
    "tie": lambda group, known: len({row["known_at"] for row in known}) < len(known),
    "correction": lambda group, known: len({row["known_at"] for row in known}) > 1,
    "correction after asof": lambda group, known: 0 < len(known) < len(group),
    "withdrawn": lambda group, known: bool(known) and max(known, key=_newness)["value"] is None,
    "late news": lambda group, known: any(
        (row["known_at"].date() - row["valid_from"]).days >= _DAYS for row in known
    ),
    "known exactly at asof": lambda group, known: False,  # needs asof, see `kinds`
}


def questions() -> "SearchStrategy[tuple[pa.Table, datetime]]":
    """Hypothesis strategy: valid rows with every kind of trouble, and a moment to ask at.

    Few entities, days and moments, so that ties and corrections are common.
    """
    from hypothesis import strategies as st

    @st.composite
    def draw_question(draw: "DrawFn") -> tuple[pa.Table, datetime]:
        periods = st.tuples(
            st.sampled_from(ENTITIES),
            st.sampled_from(_FACTS + _EARLY),
            st.integers(0, _DAYS - 1),  # first day
        )
        # Several versions of one period make ties and corrections.
        versions = st.dictionaries(
            st.tuples(st.sampled_from((0, 1, 2, 30)), st.integers(1, 3)),  # delay, ingest
            st.tuples(
                st.one_of(st.none(), st.integers(1, 9), st.integers(1, 9)),
                st.sampled_from((None, 1, 3)),  # length in days
            ),
            min_size=1,
            max_size=4,
        )
        rows: list[Row] = []
        for period, made in draw(st.dictionaries(periods, versions, max_size=12)).items():
            entity, field, day = period
            valid_from = FIRST_DAY + timedelta(days=day)
            for (delay, ingest), (value, length) in made.items():
                early = 2 if field in _EARLY else 0
                known_day = valid_from + timedelta(days=delay - early)
                rows.append(
                    {
                        "entity_id": entity,
                        "field": field,
                        "value": value,
                        "valid_from": valid_from,
                        "valid_to": valid_from + timedelta(days=length) if length else None,
                        "known_at": datetime.combine(known_day, time(23), UTC),
                        "source": "synthetic",
                        "ingest_id": f"{ingest:06d}-synthetic-00000000",
                    }
                )
        anywhere = st.integers(-3 * 24, 40 * 24).map(
            lambda hours: datetime.combine(FIRST_DAY, time(), UTC) + timedelta(hours=hours)
        )
        moments: list[datetime] = [row["known_at"] for row in rows]
        if moments:
            # Once everything is known, news that came weeks late counts too.
            afterwards = st.just(max(moments) + timedelta(hours=1))
            asof = draw(st.one_of(st.sampled_from(moments), anywhere, afterwards))
        else:
            asof = draw(anywhere)
        return pa.Table.from_pylist(rows, SCHEMA), asof

    return draw_question()
