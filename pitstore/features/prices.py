"""Features made of prices and volumes, counted in sessions.

Each formula turns a panel into one value for each session that has enough sessions before
it. `evaluate` takes the last of them and a history takes them all, so the two can't differ.
"""

from collections.abc import Callable, Sequence
from datetime import date

import numpy as np
import polars as pl

from pitstore.calendars import trading_calendar
from pitstore.corpactions import newest_sessions, total_return_index
from pitstore.features.histories import HISTORIES, History, history_frame
from pitstore.features.panel import Matrix, Panel, one_per_entity, recent
from pitstore.interfaces import AsOfView
from pitstore.registry import Feature, feature

Formula = Callable[[Panel], Matrix]

_ADJUSTED = ("close", "split", "dividend")
_SESSIONS_IN_A_YEAR = 252


def _price_feature(name: str, inputs: Sequence[str], back: int) -> Callable[[Formula], Feature]:
    """Register a formula that needs `back` sessions before the one it describes."""

    def register(formula: Formula) -> Feature:
        def newest(view: AsOfView, entities: Sequence[str]) -> pl.DataFrame:
            panel = recent(view, entities, back)
            if not panel.entities:
                return one_per_entity(entities, [], [])
            return one_per_entity(entities, panel.entities, formula(panel)[:, -1])

        def series(view: AsOfView, entity: str, start: date, end: date) -> pl.DataFrame:
            calendar = trading_calendar()
            spans = newest_sessions(view, [entity], calendar)
            last = min(end, spans["newest"].item()) if len(spans) else start
            sessions = calendar.between(start, last) if len(spans) else []
            if not sessions:
                return history_frame([], [])
            spans = spans.with_columns(
                pl.lit(calendar.back(sessions[0], back)).alias("first"),
                pl.lit(sessions[-1]).alias("last"),
            )
            return history_frame(sessions, formula(Panel(view, spans, calendar))[0])

        HISTORIES[name] = History(tuple(inputs), series)
        return feature(name=name, inputs=inputs)(newest)

    return register


@_price_feature("close_adj", _ADJUSTED, back=0)
def close_adj(panel: Panel) -> Matrix:
    return panel.close_adj


@_price_feature("ret_1d", _ADJUSTED, back=1)
def ret_1d(panel: Panel) -> Matrix:
    return _change(panel.close_adj, 0, 1)


@_price_feature("ret_21d", _ADJUSTED, back=21)
def ret_21d(panel: Panel) -> Matrix:
    return _change(panel.close_adj, 0, 21)


@_price_feature("ret_252d_skip21", _ADJUSTED, back=252)
def ret_252d_skip21(panel: Panel) -> Matrix:
    """A year's return without its last month, the usual measure of momentum."""
    return _change(panel.close_adj, 21, 252)


@_price_feature("vol_63d", _ADJUSTED, back=63)
def vol_63d(panel: Panel) -> Matrix:
    returns = _change(panel.close_adj, 0, 1)
    mean = _sum(returns, 63) / 63
    squares = _sum(returns, 63, less=mean, power=2)
    return np.asarray(np.sqrt(squares / 62) * np.sqrt(_SESSIONS_IN_A_YEAR), dtype=np.float64)


@_price_feature("dollar_volume_21d", ("close", "volume"), back=20)
def dollar_volume_21d(panel: Panel) -> Matrix:
    """Raw on purpose: a split changes price and volume by opposite factors."""
    return _sum(panel.raw("close") * panel.raw("volume"), 21) / 21


def _tr_index(view: AsOfView, entity: str, start: date, end: date) -> pl.DataFrame:
    index = total_return_index(view, [entity], start, end)
    return index.select("session", pl.col("tr_index").alias("value"))


HISTORIES["tr_index"] = History(_ADJUSTED, _tr_index)
"""Only a history: the value of one session means nothing without the first."""


def _change(prices: Matrix, new: int, old: int) -> Matrix:
    """The return from `old` sessions back to `new` sessions back, for every session."""
    width = prices.shape[1]
    before = prices[:, : width - old]
    after = prices[:, old - new : width - new]
    return after / np.where(before > 0, before, np.nan) - 1


def _sum(values: Matrix, n: int, less: Matrix | float = 0.0, power: int = 1) -> Matrix:
    """For every session, the sum of (value - `less`) ** `power` over its last `n` sessions.

    Added one session at a time, so the last bit of a sum doesn't depend on how many entities
    or sessions were asked for. NumPy's own sum picks its order by the shape of the matrix.
    """
    width = values.shape[1] - n + 1
    total = np.zeros((values.shape[0], width))
    for step in range(n):
        term = values[:, step : step + width] - less
        total += term if power == 1 else term * term
    return total
