"""The decorator for features that work on a panel."""

from collections.abc import Callable, Sequence
from datetime import date

import polars as pl

from pitstore.calendars import trading_calendar
from pitstore.corpactions import newest_sessions
from pitstore.errors import InvalidFeature, UnknownField
from pitstore.features.histories import HISTORIES, History, history_frame
from pitstore.features.panel import FORMULAS, Formula, Matrix, Panel, Reads, newest_values, recent
from pitstore.interfaces import AsOfView
from pitstore.registry import feature

PanelFunction = Callable[[Panel], Matrix]


def formula(
    name: str, inputs: Sequence[str], back: int = 0, *, series: bool = False
) -> Callable[[PanelFunction], PanelFunction]:
    """Register a feature that turns a panel into one value for each session that has `back`
    sessions before it.

    `evaluate` takes the last of them. With `series`, a history takes them all, so the two
    can't differ.

    `inputs` are stored fields or features registered before with this decorator, so no
    feature can use itself, not even through others.
    """

    def register(function: PanelFunction) -> PanelFunction:
        made = Formula(name, tuple(inputs), back, function, series)
        for used in made.uses:
            if used not in FORMULAS:
                raise UnknownField(f"{name} uses {used!r}, which is no field or earlier feature")
            if (back or series) and not FORMULAS[used].series:
                raise InvalidFeature(f"{name} needs past values of {used}, which has none")

        def newest(view: AsOfView, entities: Sequence[str]) -> pl.DataFrame:
            return newest_values(made, recent(view, entities, [made]), entities)

        def history(view: AsOfView, entity: str, start: date, end: date) -> pl.DataFrame:
            return _history(made, view, entity, start, end)

        feature(name=name, inputs=sorted(made.needs()))(newest)
        FORMULAS[name] = made
        if series:
            HISTORIES[name] = History(tuple(sorted(made.needs())), history)
        return function

    return register


def _history(made: Formula, view: AsOfView, entity: str, start: date, end: date) -> pl.DataFrame:
    calendar = trading_calendar()
    spans = newest_sessions(view, [entity], calendar)
    last = min(end, spans["newest"].item()) if len(spans) else start
    sessions = calendar.between(start, last) if len(spans) else []
    if not sessions:
        return history_frame([], [])
    spans = spans.with_columns(
        pl.lit(sessions[0]).alias("start"), pl.lit(sessions[-1]).alias("last")
    )
    reads = Reads(view, spans, [made], calendar)
    return history_frame(sessions, reads.value(made, reads.wanted)[0])
