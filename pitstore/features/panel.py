"""Prices as a matrix: one row per entity, one column per session, NaN where there's none.

Because every session has a column, moving n columns is moving n sessions, whether or not
there was a price in between.
"""

from collections.abc import Sequence
from datetime import date
from functools import cached_property

import numpy as np
import numpy.typing as npt
import polars as pl

from pitstore.calendars import TradingCalendar, trading_calendar
from pitstore.corpactions import adjust, newest_sessions, session_grid
from pitstore.interfaces import AsOfView

Matrix = npt.NDArray[np.float64]


class Panel:
    """The sessions `first` to `last` of each entity, which must be equally many."""

    def __init__(self, view: AsOfView, spans: pl.DataFrame, calendar: TradingCalendar) -> None:
        self._view = view
        self._spans = spans.sort("entity_id")
        self._calendar = calendar
        self.entities: list[str] = self._spans["entity_id"].to_list()

    @property
    def newest(self) -> pl.DataFrame:
        """`entity_id` and `newest`, the session of its newest known close."""
        return self._spans.select("entity_id", "newest")

    @cached_property
    def _grid(self) -> pl.DataFrame:
        return session_grid(self._spans, self._calendar)

    @cached_property
    def close_adj(self) -> Matrix:
        adjusted = adjust(self._view, self._grid, self._spans, self._calendar)
        return self._matrix(adjusted["close_adj"])

    def raw(self, field: str) -> Matrix:
        """A field of `facts/price` as it's stored."""
        first, last = self._spans["first"].min(), self._spans["last"].max()
        if not (isinstance(first, date) and isinstance(last, date)):
            return np.empty((0, 0))
        rows = self._view.history(self.entities, [field], first, last).select(
            "entity_id", pl.col("valid_from").alias("session"), "value"
        )
        joined = self._grid.join(rows, on=["entity_id", "session"], how="left")
        return self._matrix(joined.sort("entity_id", "session")["value"])

    def _matrix(self, values: pl.Series) -> Matrix:
        numbers: Matrix = values.fill_null(float("nan")).to_numpy()
        width = len(numbers) // max(len(self.entities), 1)
        return numbers.reshape(len(self.entities), width)


def recent(view: AsOfView, entities: Sequence[str], back: int) -> Panel:
    """The newest known close of each entity and the `back` sessions before it."""
    calendar = trading_calendar()
    spans = newest_sessions(view, entities, calendar)
    first = {day: calendar.back(day, back) for day in spans["newest"].unique()}
    spans = spans.with_columns(
        pl.Series("first", [first[day] for day in spans["newest"]], pl.Date()),
        pl.col("newest").alias("last"),
    )
    return Panel(view, spans, calendar)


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
