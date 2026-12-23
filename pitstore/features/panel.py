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
from pitstore.model import group_of

Matrix = npt.NDArray[np.float64]


class Formula(NamedTuple):
    """A feature that works on a panel. `back` is how many earlier sessions it needs."""

    name: str
    inputs: tuple[str, ...]
    back: int
    function: Callable[["Panel"], Matrix]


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
        self._formulas = formulas
        self._calendar = calendar
        self._matrices: dict[str, Matrix] = {}
        self.entities: list[str] = self._spans["entity_id"].to_list()
        self.newest = self._spans.select("entity_id", "newest")

    def panel(self, formula: Formula) -> "Panel":
        return Panel(self, formula)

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
        """The newest value of every declared field that companies report, in one question."""
        declared = {field for formula in self._formulas for field in formula.inputs}
        reported = [field for field in declared if group_of(field).group == "fundamental"]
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
        back = max(formula.back for formula in self._formulas if field in formula.inputs)
        first = {day: self._calendar.back(day, back) for day in self._spans["start"].unique()}
        return self._spans.with_columns(
            pl.Series("first", [first[day] for day in self._spans["start"]], pl.Date())
        )

    def _matrix(self, values: pl.Series) -> Matrix:
        numbers: Matrix = values.fill_null(float("nan")).to_numpy()
        width = len(numbers) // max(len(self.entities), 1)
        return numbers.reshape(len(self.entities), width)


class Panel:
    """What one formula may see: its declared inputs, and `back` sessions before the first
    one that a value is wanted for."""

    def __init__(self, reads: Reads, formula: Formula) -> None:
        self._reads = reads
        self._formula = formula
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

    def latest(self, field: str) -> pl.DataFrame:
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
        return matrix[:, matrix.shape[1] - self._reads.wanted - self._formula.back :]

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
    return one_per_entity(entities, reads.entities, formula.function(reads.panel(formula))[:, -1])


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
