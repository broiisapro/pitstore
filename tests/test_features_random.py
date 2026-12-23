"""Random prices, gaps, splits and dividends, compared with the definitions word by word."""

from datetime import date, datetime
from math import sqrt
from random import Random
from statistics import fmean, stdev
from typing import TYPE_CHECKING, Any

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from pitstore.calendars import trading_calendar
from pitstore.features import evaluate, evaluate_history
from pitstore.registry import REGISTRY
from tests.test_features import evening, row, view

if TYPE_CHECKING:
    from hypothesis.strategies import DrawFn

Rows = list[dict[str, Any]]

CALENDAR = trading_calendar("XNYS")
DAYS = CALENDAR.between(date(2017, 11, 1), date(2018, 12, 31))  # 42 sessions more than 252
NEWEST = len(DAYS) - 1
PRICE_FEATURES = [
    "close_adj", "ret_1d", "ret_21d", "ret_252d_skip21", "vol_63d", "dollar_volume_21d",
]  # fmt: skip


@st.composite
def markets(draw: "DrawFn") -> tuple[Rows, int]:
    """Rows of one entity, and the position of the session after which the question is asked."""
    random = Random(draw(st.integers(0, 2**32)))
    # Gaps and actions fall near the sessions that features look at.
    near = st.one_of(
        st.integers(NEWEST - 64, NEWEST), st.sampled_from([NEWEST - 252, NEWEST - 251])
    )
    gaps = draw(st.sets(near, max_size=2))
    asked = NEWEST - draw(st.sampled_from([0, 0, 0, 1, 5]))
    rows: Rows = []
    price = 100.0
    for position, day in enumerate(DAYS):
        price = max(1.0, round(price * (1 + random.uniform(-0.04, 0.041)), 2))
        if position not in gaps:
            rows.append(row("close", price, day))
            rows.append(row("volume", float(random.randint(1, 9) * 100), day))
    for field, values in (("split", (2.0, 3.0, 0.5)), ("dividend", (0.25, 1.0))):
        for position in draw(st.sets(st.integers(NEWEST - 260, NEWEST), max_size=2)):
            notice = draw(st.sampled_from([0, 1, 10]))
            known_at = evening(DAYS[position - notice])
            rows.append(row(field, draw(st.sampled_from(values)), DAYS[position], known_at))
    rows.append(row("shares_outstanding", 1000.0, date(2018, 9, 30), evening(date(2018, 11, 5))))
    rows.append(row("book_equity", 5000.0, date(2018, 9, 30), evening(date(2018, 11, 5))))
    year = date(2017, 1, 1), date(2018, 1, 1)
    filed = evening(date(2018, 2, 20))
    rows.append(row("net_income_fy", 700.0, year[0], filed, valid_to=year[1]))
    rows.append(row("fx_usdcad", 1.31, date(2018, 12, 3), entity="USDCAD"))
    return rows, asked


def by_definition(name: str, rows: Rows, asof: datetime) -> float | None:
    """One number, from the definitions and plain Python."""
    known = [one for one in rows if one["known_at"] <= asof]
    close, volume, split, dividend = (
        {one["valid_from"]: one["value"] for one in known if one["field"] == field}
        for field in ("close", "volume", "split", "dividend")
    )
    s0 = max(close)

    def back(n: int) -> date:
        return DAYS[DAYS.index(s0) - n]

    def adjusted(day: date) -> float | None:
        price = close.get(day)
        for ex_date in sorted(split.keys() | dividend.keys(), reverse=True):
            if day < ex_date <= s0 and price is not None:
                ratio = split.get(ex_date, 1.0)
                price /= ratio
                if ex_date in dividend:
                    before = close.get(DAYS[DAYS.index(ex_date) - 1])
                    factor = None if before is None else 1 - dividend[ex_date] * ratio / before
                    price = None if factor is None or factor <= 0 else price * factor
        return price

    def change(new: int, old: int) -> float | None:
        after, before = adjusted(back(new)), adjusted(back(old))
        return None if after is None or before is None else after / before - 1

    if name == "close_adj":
        return adjusted(s0)
    if name == "vol_63d":
        returns = [change(n, n + 1) for n in range(63)]
        complete = [one for one in returns if one is not None]
        return stdev(complete) * sqrt(252) if len(complete) == 63 else None
    if name == "dollar_volume_21d":
        days = [back(n) for n in range(21)]
        if any(day not in close or day not in volume for day in days):
            return None
        return fmean(close[day] * volume[day] for day in days)
    return change(*{"ret_1d": (0, 1), "ret_21d": (0, 21), "ret_252d_skip21": (21, 252)}[name])


def close_to(wanted: float | None) -> Any:
    return None if wanted is None else pytest.approx(wanted, rel=1e-9, abs=1e-12)


@settings(max_examples=60, deadline=None)
@given(markets())
def test_price_features_match_their_definitions(market: tuple[Rows, int]) -> None:
    rows, asked = market
    asof = evening(DAYS[asked])
    found = evaluate(PRICE_FEATURES, view(asof, *rows), ["AAA"]).row(0, named=True)
    for name in PRICE_FEATURES:
        assert found[name] == close_to(by_definition(name, rows, asof)), name


@settings(max_examples=30, deadline=None)
@given(markets(), st.integers(0, 40))
def test_a_series_agrees_with_asking_for_one_session(
    market: tuple[Rows, int], earlier: int
) -> None:
    compare_series_with_sessions(*market, earlier)


def test_a_series_before_a_dividend_whose_factor_is_unknown() -> None:
    """The close of 7 November is missing, and the dividend goes ex on the 8th."""
    ex_date = DAYS.index(date(2018, 11, 8))
    rows = [
        row("close", 100.0 + position % 7, day)
        for position, day in enumerate(DAYS)
        if position != ex_date - 1
    ]
    rows += [row("volume", 100.0, one["valid_from"]) for one in rows]
    rows.append(row("dividend", 0.25, DAYS[ex_date]))
    sixth = DAYS[ex_date - 2]
    before = evaluate(["ret_1d"], view(evening(sixth), *rows), ["AAA"])
    assert before["ret_1d"].item() is not None
    later = evaluate_history("ret_1d", view(evening(DAYS[NEWEST]), *rows), "AAA", sixth, sixth)
    assert later["value"].to_list() == [None]
    compare_series_with_sessions(rows, NEWEST, NEWEST - ex_date + 2)


def compare_series_with_sessions(rows: Rows, asked: int, earlier: int) -> None:
    asof = evening(DAYS[asked])
    seen = view(asof, *rows)
    newest = evaluate(PRICE_FEATURES, seen, ["AAA"])
    session = DAYS[asked - earlier]
    # What the world looks like from this moment if nothing had happened after that session.
    cut = view(asof, *[one for one in rows if one["valid_from"] <= session])
    then = evaluate(PRICE_FEATURES, cut, ["AAA"])
    traded = any(one["field"] == "close" and one["valid_from"] == session for one in rows)
    # A later dividend without a close on the session before it: its factor is unknown, and so
    # is every adjusted price before it. The shorter view hasn't got that dividend.
    closes = {one["valid_from"] for one in rows if one["field"] == "close"}
    unknown = any(
        one["field"] == "dividend"
        and session < one["valid_from"] <= DAYS[asked]
        and DAYS[DAYS.index(one["valid_from"]) - 1] not in closes
        for one in rows
    )
    for name in PRICE_FEATURES:
        series = evaluate_history(name, seen, "AAA", DAYS[asked - 40], DAYS[asked])
        # The newest value is the same to the last bit, whichever way it's asked for.
        assert series["value"][-1] == newest[name].item(), name
        whole = dict(zip(series["session"], series["value"], strict=True))
        # `close_adj` differs by design: later splits change the older prices.
        if traded and name != "close_adj":
            wanted = None if unknown and name != "dollar_volume_21d" else then[name].item()
            assert whole[session] == close_to(wanted), name


@settings(max_examples=20, deadline=None)
@given(markets())
def test_company_does_not_change_a_value(market: tuple[Rows, int]) -> None:
    """Alone or among others, asked for alone or with other features: the same bits."""
    rows, asked = market
    others = [
        one | {"entity_id": f"B{number}", "value": one["value"] * (1 + number / 7)}
        for number in range(3)
        for one in rows
        if one["field"] in ("close", "volume") and one["valid_from"] <= DAYS[NEWEST - number]
    ]
    seen = view(evening(DAYS[asked]), *rows, *others)
    together = evaluate(REGISTRY.names(), seen, ["B2", "AAA", "B0", "B1"])
    for entity in ("AAA", "B1"):
        chosen = together.row(together["entity_id"].index_of(entity), named=True)
        for name in REGISTRY.names():
            assert evaluate([name], seen, [entity])[name].item() == chosen[name], name
