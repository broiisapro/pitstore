"""The exchange rate, which is the same for every entity."""

from collections.abc import Sequence
from datetime import date

import polars as pl

from pitstore.calendars import trading_calendar
from pitstore.features.histories import HISTORIES, History
from pitstore.features.panel import one_per_entity
from pitstore.interfaces import AsOfView
from pitstore.policies import new_york_day
from pitstore.registry import feature

_FIELD = "fx_usdcad"
_PAIR = "USDCAD"


@feature(name="fx_usdcad", inputs=(_FIELD,))
def fx_usdcad(view: AsOfView, entities: Sequence[str]) -> pl.DataFrame:
    rate = view.latest([_PAIR], [_FIELD])["value"].to_list() or [None]
    everyone = sorted(set(entities))
    return one_per_entity(everyone, everyone, rate * len(everyone))


def _series(view: AsOfView, entity: str, start: date, end: date) -> pl.DataFrame:
    """The newest rate on each session. Banks and exchanges have different holidays."""
    calendar = trading_calendar()
    sessions = calendar.between(start, min(end, new_york_day(view.asof)))
    wanted = pl.DataFrame({"session": sessions}, schema={"session": pl.Date()})
    rates = view.history([_PAIR], [_FIELD], calendar.first, end)
    return wanted.join_asof(
        rates.select("valid_from", "value"), left_on="session", right_on="valid_from"
    ).select("session", "value")


HISTORIES["fx_usdcad"] = History((_FIELD,), _series)
