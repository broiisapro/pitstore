"""Adjusts raw closes when they're read, so that no stored price contains the future.

`docs/architecture.md` has the formula and a worked example.
"""

from collections.abc import Sequence
from datetime import date

import polars as pl

from pitstore.calendars import TradingCalendar, trading_calendar
from pitstore.interfaces import AsOfView

_NAN = float("nan")  # stands for "unknown" in products, where a null would be skipped

_COLUMNS = {
    "entity_id": pl.String(),
    "session": pl.Date(),
    "close": pl.Float64(),
    "close_adj": pl.Float64(),
}


def adjusted_closes(
    view: AsOfView, entities: Sequence[str], start: date, end: date, *, exchange: str = "XNYS"
) -> pl.DataFrame:
    """Raw and adjusted close of every session from `start` to `end`, both included.

    Columns are `entity_id`, `session`, `close` and `close_adj`, sorted. An entity's rows stop
    at its newest known close, and one without any known close has none. A session without a
    price is a row with nulls. `close_adj` is also null when a factor can't be known: the
    close before a dividend is missing, or the dividend is as large as that close.
    """
    calendar = trading_calendar(exchange)
    spans = newest_sessions(view, entities, calendar)
    last = spans["newest"].max()
    sessions = calendar.between(start, last) if isinstance(last, date) and start <= last else []
    if not sessions or end < sessions[0]:
        return pl.DataFrame(schema=_COLUMNS)
    spans = spans.with_columns(
        pl.lit(sessions[0]).alias("first"),
        pl.min_horizontal("newest", pl.lit(end)).alias("last"),
    )
    # Read up to the newest close even if `end` is earlier: a later dividend changes the
    # prices before it, and its factor needs the close of the session before its ex-date.
    closes = stored_closes(view, spans["entity_id"].to_list(), sessions[0], sessions[-1])
    return adjust(session_grid(spans, calendar), spans, closes, view.actions(entities), calendar)


def stored_closes(view: AsOfView, entities: Sequence[str], first: date, last: date) -> pl.DataFrame:
    """Raw closes as `entity_id`, `session` and `close`."""
    return view.history(entities, ["close"], first, last).select(
        "entity_id", pl.col("valid_from").alias("session"), pl.col("value").alias("close")
    )


def newest_sessions(
    view: AsOfView, entities: Sequence[str], calendar: TradingCalendar
) -> pl.DataFrame:
    """`entity_id` and `newest`, the session of its newest known close, if it has one."""
    latest = view.latest(entities, ["close"])
    return latest.select("entity_id", _on_or_before(latest["valid_from"], calendar, "newest"))


def session_grid(spans: pl.DataFrame, calendar: TradingCalendar) -> pl.DataFrame:
    """Every session from `first` to `last` of each `entity_id`, sorted."""
    first, last = spans["first"].min(), spans["last"].max()
    if not (isinstance(first, date) and isinstance(last, date)):
        return pl.DataFrame(schema={"entity_id": pl.String(), "session": pl.Date()})
    sessions = pl.DataFrame(
        {"session": calendar.between(first, last)}, schema={"session": pl.Date()}
    )
    return (
        spans.join(sessions, how="cross")
        .filter(pl.col("session").is_between("first", "last"))
        .select("entity_id", "session")
        .sort("entity_id", "session")
    )


def adjust(
    grid: pl.DataFrame,
    spans: pl.DataFrame,
    closes: pl.DataFrame,
    actions: pl.DataFrame,
    calendar: TradingCalendar,
) -> pl.DataFrame:
    """`grid` with `close` and `close_adj`.

    `spans` has the `first` and `newest` session of each entity, and `closes` must hold every
    raw close between the two, also after the last session of the grid.
    """
    actions = actions.join(spans, on="entity_id")
    actions = actions.filter(
        pl.col("ex_date") > pl.col("first"), pl.col("ex_date") <= pl.col("newest")
    )
    prices = (
        grid.join(closes, on=["entity_id", "session"], how="left")
        # The first ex-date after a session is the first one on or after the next day.
        .with_columns(pl.col("session").dt.offset_by("1d").alias("next_day"))
        .sort("entity_id", "session")
        .join_asof(
            _factors(actions, closes, calendar),
            left_on="next_day",
            right_on="ex_date",
            by="entity_id",
            strategy="forward",
            check_sortedness=False,  # both are sorted within each entity
        )
    )
    adjusted = pl.col("close") * pl.col("factor").fill_null(1.0)
    return prices.select(
        "entity_id", "session", "close", adjusted.fill_nan(None).alias("close_adj")
    ).sort("entity_id", "session")


def total_return_index(
    view: AsOfView, entities: Sequence[str], start: date, end: date, *, exchange: str = "XNYS"
) -> pl.DataFrame:
    """What 1 invested at the close of the first session in the range became.

    Columns are `entity_id`, `session` and `tr_index`. Dividends are reinvested. All of an
    entity's values are null if it has no adjusted close on that first session.
    """
    prices = adjusted_closes(view, entities, start, end, exchange=exchange)
    base = pl.col("close_adj").first().over("entity_id")
    return prices.select(
        "entity_id",
        "session",
        pl.when(base > 0).then(pl.col("close_adj") / base).alias("tr_index"),
    )


def _factors(
    actions: pl.DataFrame, closes: pl.DataFrame, calendar: TradingCalendar
) -> pl.DataFrame:
    """For each ex-date, the product of its factor and all later ones. NaN means unknown.

    Multiplying from the newest action backwards gives a session the same factor, to the last
    bit, whatever range was asked for.
    """
    days = (
        actions.group_by("entity_id", "ex_date")
        .agg(
            pl.col("value").filter(pl.col("kind") == "split").first().alias("ratio"),
            pl.col("value").filter(pl.col("kind") == "dividend").first().alias("dividend"),
        )
        .with_columns(pl.col("ratio").fill_null(1.0))
    )
    day_before = days["ex_date"].dt.offset_by("-1d")
    days = days.with_columns(_on_or_before(day_before, calendar, "session")).join(
        closes, on=["entity_id", "session"], how="left"
    )
    # A dividend is per share as they are on the ex-date, so an old share got `ratio` of them.
    kept = 1 - pl.col("dividend") * pl.col("ratio") / pl.col("close")
    after_dividend = (
        pl.when(pl.col("dividend").is_null())
        .then(1.0)
        .when((pl.col("close") > 0) & (kept > 0))
        .then(kept)
        .otherwise(_NAN)
    )
    after_split = pl.when(pl.col("ratio") > 0).then(1 / pl.col("ratio")).otherwise(_NAN)
    return (
        days.with_columns((after_split * after_dividend).alias("factor"))
        .sort("entity_id", "ex_date", descending=[False, True])
        .select("entity_id", "ex_date", pl.col("factor").cum_prod().over("entity_id"))
        .sort("entity_id", "ex_date")
    )


def _on_or_before(days: pl.Series, calendar: TradingCalendar, name: str) -> pl.Series:
    """The session on or before each day. Few days differ, so each is looked up once."""
    sessions = {day: calendar.on_or_before(day) for day in days.unique()}
    return pl.Series(name, [sessions[day] for day in days], pl.Date())
