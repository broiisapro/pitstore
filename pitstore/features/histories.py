"""Which features can be asked for as a series, and how each is worked out."""

from collections.abc import Callable, Sequence
from datetime import date
from typing import NamedTuple

import numpy as np
import numpy.typing as npt
import polars as pl

from pitstore.errors import PitstoreError
from pitstore.features.panel import finite
from pitstore.interfaces import AsOfView

HistoryFunction = Callable[[AsOfView, str, date, date], pl.DataFrame]


class NoHistory(PitstoreError, ValueError):
    """A feature whose past values can't be told from one moment without hindsight."""


class History(NamedTuple):
    """`function(view, entity, start, end)` gives `session` and `value`."""

    inputs: tuple[str, ...]
    function: HistoryFunction


HISTORIES: dict[str, History] = {}


def history(name: str, inputs: Sequence[str]) -> Callable[[HistoryFunction], HistoryFunction]:
    """Register the decorated function as the series of a name."""

    def register(function: HistoryFunction) -> HistoryFunction:
        HISTORIES[name] = History(tuple(inputs), function)
        return function

    return register


def history_frame(sessions: Sequence[date], values: npt.ArrayLike) -> pl.DataFrame:
    """The shape a `HistoryFunction` returns. NaN and infinity become null."""
    frame = pl.DataFrame(
        {"session": list(sessions), "value": np.asarray(values, dtype=np.float64)},
        schema={"session": pl.Date(), "value": pl.Float64()},
    )
    return frame.with_columns(finite(pl.col("value")))
