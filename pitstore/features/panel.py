"""Prices as a matrix: one row per entity, one column per session, NaN where there's none.

Because every session has a column, moving n columns is moving n sessions, whether or not
there was a price in between.

`Reads` asks the view for everything once, however many features are wanted. A feature gets a
`Panel`: the same numbers, cut to the sessions it needs and to the inputs it declared.
"""

from collections.abc import Callable, Sequence
from datetime import date
from functools import cached_property
from typing import NamedTuple

import numpy as np
import numpy.typing as npt
import polars as pl

from pitstore.calendars import TradingCalendar, trading_calendar
from pitstore.corpactions import adjust, newest_sessions, session_grid, stored_closes
from pitstore.errors import UndeclaredInput
from pitstore.interfaces import AsOfView
from pitstore.model import FIELDS, group_of

Matrix = npt.NDArray[np.float64]


class Formula(NamedTuple):
    """A feature that works on a panel.

    `inputs` are stored fields and other formulas. `back` is how many earlier sessions of them
    it needs. With `series` it has a value for every session and not only for the newest.
    """

    name: str
    inputs: tuple[str, ...]
    back: int
    function: Callable[["Panel"], Matrix]
    series: bool = False

    @property
    def uses(self) -> tuple[str, ...]:
        """The other formulas among its inputs, sorted. A stored field with the same name as a
        feature is the field."""
        return tuple(sorted(one for one in self.inputs if one not in FIELDS))

    def needs(self) -> dict[str, int]:
        """Every stored field it reads, itself or through another formula, and how many
        sessions back. They're in the order they were declared in."""
        found: dict[str, int] = {}
        for one in self.inputs:
            below = FORMULAS[one].needs() if one in self.uses else {one: 0}
            for field, back in below.items():
                found[field] = max(found.get(field, 0), self.back + back)
        return found


FORMULAS: dict[str, Formula] = {}
"""Features that can share their reads. `evaluate` calls any other one by itself."""


class Reads:
    """What some formulas need of some entities. Each thing is read once, when it's first used.

    `spans` has an `entity_id`, its `newest` session, and the `start` and `last` session that
    values are wanted for. All entities have equally many sessions from `start` to `last`.
    """

    def __init__(
        self,
        view: AsOfView,
        spans: pl.DataFrame,
        formulas: Sequence[Formula],
        calendar: TradingCalendar,
    ) -> None:
        self._view = view
        self._spans = spans.sort("entity_id")
        self._calendar = calendar
        self._matrices: dict[str, Matrix] = {}
        self._values: dict[tuple[str, int], Matrix] = {}
        self._needs: dict[str, int] = {}
        for formula in formulas:
            for field, back in formula.needs().items():
                self._needs[field] = max(self._needs.get(field, 0), back)
        self.entities: list[str] = self._spans["entity_id"].to_list()
        self.newest = self._spans.select("entity_id", "newest")

    def panel(self, formula: Formula) -> "Panel":
        return Panel(self, formula, self.wanted)

    def value(self, formula: Formula, sessions: int) -> Matrix:
        """A formula's result for the last `sessions` sessions, worked out once."""
        key = (formula.name, sessions)
        if key not in self._values:
            self._values[key] = formula.function(Panel(self, formula, sessions))
        return self._values[key]

    @cached_property
    def wanted(self) -> int:
        """For how many sessions of each entity a value is wanted."""
        if not self.entities:
            return 0
        start, last = self._spans.select("start", "last").row(0)
        return len(self._calendar.between(start, last))

    def raw(self, field: str) -> Matrix:
        if field not in self._matrices:
            spans = self._spans_for(field)
            rows = self._closes if field == "close" else self._history(field, spans, "last")
            grid = session_grid(spans, self._calendar)
            joined = grid.join(rows, on=["entity_id", "session"], how="left")
            self._matrices[field] = self._matrix(joined.sort("entity_id", "session")[field])
        return self._matrices[field]

    @cached_property
    def close_adj(self) -> Matrix:
        spans = self._spans_for("close")
        grid = session_grid(spans, self._calendar)
        adjusted = adjust(grid, spans, self._closes, self.actions, self._calendar)
        return self._matrix(adjusted["close_adj"])

    @cached_property
    def actions(self) -> pl.DataFrame:
        return self._view.actions(self.entities)

    @cached_property
    def reports(self) -> pl.DataFrame:
        """The newest value of every needed field that companies report, in one question."""
        reported = [field for field in self._needs if group_of(field).group == "fundamental"]
        return self._view.latest(self.entities, sorted(reported))

    @cached_property
    def _closes(self) -> pl.DataFrame:
        # Up to the newest close and not only to `last`, because adjusting needs them.
        return self._history("close", self._spans_for("close"), "newest")

    def _history(self, field: str, spans: pl.DataFrame, until: str) -> pl.DataFrame:
        first, last = spans["first"].min(), spans[until].max()
        if not (isinstance(first, date) and isinstance(last, date)):
            return pl.DataFrame(
                schema={"entity_id": pl.String(), "session": pl.Date(), field: pl.Float64()}
            )
        if field == "close":
            return stored_closes(self._view, self.entities, first, last)
        return self._view.history(self.entities, [field], first, last).select(
            "entity_id", pl.col("valid_from").alias("session"), pl.col("value").alias(field)
        )

    def _spans_for(self, field: str) -> pl.DataFrame:
        """`spans` with the `first` session that any formula needs this field for."""
        back = self._needs[field]
        first = {day: self._calendar.back(day, back) for day in self._spans["start"].unique()}
        return self._spans.with_columns(
            pl.Series("first", [first[day] for day in self._spans["start"]], pl.Date())
        )

    def _matrix(self, values: pl.Series) -> Matrix:
        numbers: Matrix = values.fill_null(float("nan")).to_numpy()
        width = len(numbers) // max(len(self.entities), 1)
        return numbers.reshape(len(self.entities), width)


class Panel:
    """What one formula may see: its declared inputs, for the last `wanted` sessions and `back`
    sessions before them."""

    def __init__(self, reads: Reads, formula: Formula, wanted: int) -> None:
        self._reads = reads
        self._formula = formula
        self._width = wanted + formula.back
        self.entities = reads.entities

    @property
    def newest(self) -> pl.DataFrame:
        """`entity_id` and `newest`, the session of its newest known close."""
        self._require("close")
        return self._reads.newest

    @property
    def close_adj(self) -> Matrix:
        self._require("close", "split", "dividend")
        return self._cut(self._reads.close_adj)

    def raw(self, field: str) -> Matrix:
        """A field of `facts/price` as it's stored."""
        self._require(field)
        return self._cut(self._reads.raw(field))

    def feature(self, name: str) -> Matrix:
        """The values of another feature, for as many sessions as there are here."""
        self._require(name)
        return self._reads.value(FORMULAS[name], self._width)

    def reported(self, field: str) -> pl.DataFrame:
        """The newest report of a field: `entity_id`, `value` and `valid_from`."""
        self._require(field)
        rows = self._reads.reports.filter(pl.col("field") == field)
        return rows.select("entity_id", "value", "valid_from")

    @property
    def splits(self) -> pl.DataFrame:
        """`entity_id`, `value` and `ex_date` of every split that stands."""
        self._require("split")
        rows = self._reads.actions.filter(pl.col("kind") == "split")
        return rows.select("entity_id", "value", "ex_date")

    def _cut(self, matrix: Matrix) -> Matrix:
        return matrix[:, matrix.shape[1] - self._width :]

    def _require(self, *fields: str) -> None:
        undeclared = sorted(set(fields) - set(self._formula.inputs))
        if undeclared:
            raise UndeclaredInput(f"{self._formula.name} reads {', '.join(undeclared)} undeclared")


def recent(view: AsOfView, entities: Sequence[str], formulas: Sequence[Formula]) -> Reads:
    """Reads for one value of each entity: the one at its newest known close."""
    calendar = trading_calendar()
    spans = newest_sessions(view, entities, calendar).with_columns(
        pl.col("newest").alias("start"), pl.col("newest").alias("last")
    )
    return Reads(view, spans, formulas, calendar)


def newest_values(formula: Formula, reads: Reads, entities: Sequence[str]) -> pl.DataFrame:
    """A feature's result for all `entities`, also those without any known close."""
    if not reads.entities:
        return one_per_entity(entities, [], [])
    return one_per_entity(entities, reads.entities, reads.value(formula, reads.wanted)[:, -1])


def one_per_entity(
    entities: Sequence[str], known: Sequence[str], values: npt.ArrayLike
) -> pl.DataFrame:
    """The shape of a feature's result, with null for every entity that isn't in `known`."""
    found = pl.DataFrame(
        {"entity_id": list(known), "value": np.asarray(values, dtype=np.float64)},
        schema={"entity_id": pl.String(), "value": pl.Float64()},
    )
    everyone = pl.DataFrame({"entity_id": sorted(set(entities))}, schema={"entity_id": pl.String()})
    joined = everyone.join(found, on="entity_id", how="left").sort("entity_id")
    return joined.select("entity_id", finite(pl.col("value")))


def finite(value: pl.Expr) -> pl.Expr:
    """Null instead of NaN or infinity."""
    return pl.when(value.is_finite()).then(value)
