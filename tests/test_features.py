"""Price features. Every expected number is worked out here, from the raw rows."""

from collections.abc import Iterable, Sequence
from datetime import UTC, date, datetime, time, timedelta
from typing import Any

import polars as pl
import pyarrow as pa
import pytest

from pitstore.calendars import trading_calendar
from pitstore.errors import PitstoreError, UndeclaredInput, UnknownField
from pitstore.features import NoHistory, evaluate, evaluate_history, history_names
from pitstore.features.histories import HISTORIES
from pitstore.model import SCHEMA
from pitstore.registry import REGISTRY
from pitstore.testing import MemoryView

SESSIONS = trading_calendar("XNYS")


def evening(day: date) -> datetime:
    """After 18:00 in New York, summer or winter, when the day's close is known."""
    return datetime.combine(day, time(23), UTC)


def row(
    field: str,
    value: float | None,
    day: date,
    known_at: datetime | None = None,
    entity: str = "AAA",
    valid_to: date | None = None,
) -> dict[str, Any]:
    return {
        "entity_id": entity,
        "field": field,
        "value": value,
        "valid_from": day,
        "valid_to": valid_to,
        "known_at": known_at or evening(day),
        "source": "synthetic",
        "ingest_id": "000001-synthetic-00000000",
    }


def series(
    field: str, days: Iterable[date], values: Iterable[float], entity: str = "AAA"
) -> list[dict[str, Any]]:
    return [row(field, value, day, entity=entity) for day, value in zip(days, values, strict=True)]


def view(asof: datetime, *rows: dict[str, Any]) -> MemoryView:
    return MemoryView(pa.Table.from_pylist(list(rows), SCHEMA), asof)


def value(name: str, seen: MemoryView, entity: str = "AAA") -> float | None:
    frame = evaluate([name], seen, [entity])
    assert frame["entity_id"].to_list() == [entity]
    found: float | None = frame[name].item()
    return found


# July 2018 has 21 sessions in New York: 22 weekdays without the 4th, and the 3rd is a half day.
JUNE_28, JUNE_29, JULY_31 = date(2018, 6, 28), date(2018, 6, 29), date(2018, 7, 31)


def summer(**prices: float | None) -> dict[date, float]:
    """A close of 999 on every session from 28 June to 31 July, but for those given."""
    found = dict.fromkeys(SESSIONS.between(JUNE_28, JULY_31), 999.0)
    for name, price in prices.items():
        day = datetime.strptime(f"2018_{name}", "%Y_%B_%d").replace(tzinfo=UTC).date()
        if price is None:
            del found[day]
        else:
            found[day] = price
    return found


def test_ret_21d_counts_trading_sessions_not_days() -> None:
    # From 31 July, 20 more sessions in July and then 29 June: that's 21 back. Counting days
    # gives 10 July. Counting rows gives 28 June, because 17 July has no price.
    closes = summer(June_28=50.0, June_29=80.0, July_17=None, July_31=100.0)
    assert len([day for day in closes if day.month == 7]) == 20
    seen = view(evening(JULY_31), *series("close", closes, closes.values()))
    assert value("ret_21d", seen) == pytest.approx(100 / 80 - 1)  # 0.25


def test_ret_21d_without_a_price_at_either_end_is_null() -> None:
    closes = summer(June_29=None)
    assert (
        value("ret_21d", view(evening(JULY_31), *series("close", closes, closes.values()))) is None
    )
    # A price that was withdrawn doesn't fall back to the day before.
    rows = series("close", closes := summer(), closes.values())
    rows.append(row("close", None, JULY_31, known_at=evening(JULY_31) + timedelta(hours=1)))
    assert value("ret_21d", view(evening(JULY_31) + timedelta(hours=2), *rows)) is None


def test_ret_1d_across_a_holiday_and_a_split() -> None:
    # Tuesday the 3rd and Thursday the 5th are neighbours. One old share at 120 is two at 60,
    # and they're worth 66 each on Thursday.
    third, fifth = date(2018, 7, 3), date(2018, 7, 5)
    rows = [
        *series("close", [third, fifth], [120.0, 66.0]),
        row("split", 2.0, fifth, known_at=evening(third)),
    ]
    assert value("ret_1d", view(evening(fifth), *rows)) == pytest.approx(0.1)


def test_close_adj_is_the_raw_close_at_the_newest_session() -> None:
    third, fifth = date(2018, 7, 3), date(2018, 7, 5)
    rows = [
        *series("close", [third, fifth], [120.0, 66.0]),
        row("split", 2.0, fifth, known_at=evening(third)),
    ]
    assert value("close_adj", view(evening(third), *rows)) == 120.0
    assert value("close_adj", view(evening(fifth), *rows)) == 66.0


def test_ret_252d_skip21() -> None:
    # 2018 had 251 sessions, so 31 December is 251 sessions after 29 December 2017 and 252
    # after 28 December. December had 19: 21 weekdays without the 5th, when the exchange
    # closed for a funeral, and Christmas. So 30 November is 19 back and the 28th 21 back.
    newest, skipped, oldest = date(2018, 12, 31), date(2018, 11, 28), date(2017, 12, 28)
    days = SESSIONS.between(date(2017, 12, 27), newest)
    special = {skipped: 75.0, oldest: 120.0}
    rows = series("close", days, [special.get(day, 999.0) for day in days])
    # A 2-for-1 split in May: 120 is 60 of today's dollars, and 75 / 60 - 1 = 0.25.
    rows.append(row("split", 2.0, date(2018, 5, 1), known_at=evening(date(2018, 4, 2))))
    assert value("ret_252d_skip21", view(evening(newest), *rows)) == pytest.approx(0.25)


def test_vol_63d() -> None:
    # 64 closes that go 100, 110, 100, 110, ... make 32 returns of a = 1/10 and 31 of
    # b = -1/11. Two values that differ by d have a sample variance of
    # 32 x 31 / 63 / 62 x d^2 = 16/63 x d^2. Times 252 that's 64 d^2, so the answer is
    # 8 d = 8 x (1/10 + 1/11) = 84/55.
    newest = date(2018, 12, 31)
    days = SESSIONS.between(date(2017, 12, 1), newest)[-64:]
    closes = [100.0, 110.0] * 32
    seen = view(evening(newest), *series("close", days, closes))
    assert value("vol_63d", seen) == pytest.approx(84 / 55, rel=1e-12)
    # One missing close spoils two returns, so there aren't 63 of them.
    gap = series("close", days, closes)
    del gap[30]
    assert value("vol_63d", view(evening(newest), *gap)) is None
    # The same closes with one session too few.
    assert value("vol_63d", view(evening(newest), *series("close", days[1:], closes[1:]))) is None


def test_vol_63d_of_a_price_that_never_moves_is_zero() -> None:
    days = SESSIONS.between(date(2017, 12, 1), date(2018, 12, 31))[-64:]
    seen = view(evening(days[-1]), *series("close", days, [33.33] * 64))
    assert value("vol_63d", seen) == 0.0


def test_dollar_volume_21d_uses_raw_prices_and_volumes() -> None:
    # Before the split 10 sessions of 20.00 x 100 = 2,000 dollars, from its ex-date on 11
    # sessions of 10.00 x 410 = 4,100: (20,000 + 45,100) / 21 = 3,100.
    days = SESSIONS.between(JUNE_29, JULY_31)
    before, after = days[1:11], days[11:]
    assert (len(before), len(after)) == (10, 11)
    rows = [
        *series("close", days, [999.0] + [20.0] * 10 + [10.0] * 11),
        *series("volume", days, [999.0] + [100.0] * 10 + [410.0] * 11),
        row("split", 2.0, after[0], known_at=evening(before[0])),
    ]
    assert value("dollar_volume_21d", view(evening(JULY_31), *rows)) == pytest.approx(3100.0)
    without = [one for one in rows if one["field"] != "volume" or one["valid_from"] != days[5]]
    assert value("dollar_volume_21d", view(evening(JULY_31), *without)) is None


def test_fx_usdcad_is_the_same_for_everyone() -> None:
    rows = [
        row("fx_usdcad", 1.31, JUNE_28, entity="USDCAD"),
        row("fx_usdcad", 1.32, JUNE_29, entity="USDCAD"),
        row("close", 5.0, JUNE_28),
    ]
    frame = evaluate(["fx_usdcad"], view(evening(JUNE_29), *rows), ["ZZZ", "AAA"])
    assert frame.rows() == [("AAA", 1.32), ("ZZZ", 1.32)]
    assert value("fx_usdcad", view(evening(JUNE_28), *rows)) == 1.31
    assert value("fx_usdcad", view(evening(date(2018, 6, 27)), *rows)) is None
    withdrawn = row("fx_usdcad", None, JUNE_29, evening(JULY_31), "USDCAD")
    assert value("fx_usdcad", view(evening(JULY_31), *rows, withdrawn)) is None


def test_each_entity_counts_from_its_own_newest_close() -> None:
    monday, tuesday, wednesday = (date(2018, 6, day) for day in (4, 5, 6))
    rows = [
        *series("close", [monday, tuesday, wednesday], [10.0, 20.0, 30.0], "LIVES"),
        *series("close", [monday, tuesday], [10.0, 12.0], "GONE"),
        *series("close", [wednesday], [7.0], "NEW"),
    ]
    seen = view(evening(wednesday), *rows)
    # Asked twice for LIVES, and for one that nobody has heard of.
    frame = evaluate(["ret_1d", "close_adj"], seen, ["NEW", "LIVES", "GONE", "NOBODY", "LIVES"])
    assert frame.columns == ["entity_id", "ret_1d", "close_adj"]
    assert frame.rows() == [
        ("GONE", pytest.approx(0.2), 12.0),
        ("LIVES", pytest.approx(0.5), 30.0),
        ("NEW", None, 7.0),
        ("NOBODY", None, None),
    ]


def test_evaluate_refuses_mistakes_and_handles_nothing() -> None:
    seen = view(evening(JULY_31))
    with pytest.raises(UnknownField, match="ret_22d"):
        evaluate(["ret_22d"], seen, ["AAA"])
    with pytest.raises(TypeError, match="list"):
        evaluate("ret_1d", seen, ["AAA"])
    with pytest.raises(TypeError, match="list"):
        evaluate(["ret_1d"], seen, "AAA")
    empty = evaluate(REGISTRY.names(), seen, [])
    assert empty.is_empty()
    assert dict(empty.schema) == {
        "entity_id": pl.String(),
        **{name: pl.Float64() for name in REGISTRY.names()},
    }
    assert evaluate([], seen, ["BBB", "AAA"])["entity_id"].to_list() == ["AAA", "BBB"]


# Histories


def history(
    name: str, seen: MemoryView, start: date, end: date, entity: str = "AAA"
) -> Sequence[tuple[Any, ...]]:
    frame = evaluate_history(name, seen, entity, start, end)
    assert dict(frame.schema) == {
        "entity_id": pl.String(),
        "session": pl.Date(),
        "value": pl.Float64(),
    }
    assert set(frame["entity_id"]) <= {entity}
    return frame.select("session", "value").rows()


MON, TUE, WED, THU, FRI = (date(2018, 6, day) for day in (4, 5, 6, 7, 8))


def test_history_of_prices_and_returns() -> None:
    rows = [
        *series("close", [MON, TUE, WED, THU], [100.0, 104.0, 26.0, 27.3]),
        row("split", 4.0, WED, known_at=evening(MON)),
    ]
    seen = view(evening(THU), *rows)
    assert history("close_adj", seen, MON, FRI) == [
        (MON, 25.0),
        (TUE, 26.0),
        (WED, 26.0),
        (THU, 27.3),
    ]
    # Tuesday's return needs Monday's close, which is before the range.
    wanted = [(TUE, pytest.approx(0.04)), (WED, pytest.approx(0.0)), (THU, pytest.approx(0.05))]
    assert history("ret_1d", seen, TUE, THU) == wanted
    assert history("ret_1d", seen, MON, MON) == [(MON, None)]
    # Seen from Tuesday, before the split.
    assert history("close_adj", view(evening(TUE), *rows), MON, FRI) == [(MON, 100.0), (TUE, 104.0)]


def test_history_of_the_total_return() -> None:
    rows = [
        *series("close", [MON, TUE, WED], [50.0, 40.0, 41.0]),
        row("dividend", 0.5, WED, known_at=evening(MON)),
    ]
    # 40 less the dividend of 0.50 is 39.50, and 41 / 39.5 is the gain with it reinvested.
    wanted = [(TUE, 1.0), (WED, pytest.approx(41 / 39.5))]
    assert history("tr_index", view(evening(WED), *rows), TUE, WED) == wanted
    with pytest.raises(UnknownField, match="tr_index"):
        evaluate(["tr_index"], view(evening(WED), *rows), ["AAA"])


def test_history_of_the_exchange_rate_carries_the_newest_forward() -> None:
    # Friday 1 June, then nothing on Monday (a holiday at the bank, say), and Tuesday.
    rows = [
        row("fx_usdcad", 1.29, date(2018, 6, 1), entity="USDCAD"),
        row("fx_usdcad", 1.30, TUE, entity="USDCAD"),
        row("fx_usdcad", None, WED, entity="USDCAD"),
    ]
    seen = view(evening(THU), *rows)
    # It stops on the day of the question. Wednesday's rate was withdrawn.
    assert history("fx_usdcad", seen, MON, FRI) == [
        (MON, 1.29),
        (TUE, 1.30),
        (WED, None),
        (THU, None),
    ]
    assert history("fx_usdcad", seen, date(2018, 5, 31), date(2018, 6, 1)) == [
        (date(2018, 5, 31), None),
        (date(2018, 6, 1), 1.29),
    ]


def test_history_of_the_exchange_rate_has_no_days_to_come() -> None:
    seen = view(evening(THU), row("fx_usdcad", 1.29, MON, entity="USDCAD"))
    assert history("fx_usdcad", seen, FRI, FRI) == []
    assert history("fx_usdcad", seen, THU, FRI) == [(THU, 1.29)]
    assert history("fx_usdcad", seen, FRI, MON) == []


def test_history_refuses_what_it_cannot_answer_honestly() -> None:
    seen = view(evening(THU), *series("close", [MON], [1.0]))
    for name in ("mkt_cap", "book_to_market", "earnings_yield"):
        with pytest.raises(NoHistory, match="each moment"):
            evaluate_history(name, seen, "AAA", MON, FRI)
    assert issubclass(NoHistory, PitstoreError)
    with pytest.raises(UnknownField, match="ret_22d"):
        evaluate_history("ret_22d", seen, "AAA", MON, FRI)
    assert history("ret_1d", seen, FRI, MON) == []
    assert history("ret_1d", seen, MON, FRI, "NOBODY") == []
    without = {"mkt_cap", "book_to_market", "earnings_yield"}
    assert set(history_names()) == set(REGISTRY.names()) - without | {"tr_index"}


def test_a_history_is_held_to_the_declared_inputs(monkeypatch: pytest.MonkeyPatch) -> None:
    seen = view(evening(MON), *series("close", [MON], [1.0]))
    monkeypatch.setitem(HISTORIES, "ret_1d", HISTORIES["ret_1d"]._replace(inputs=("volume",)))
    with pytest.raises(UndeclaredInput, match="ret_1d reads close"):
        evaluate_history("ret_1d", seen, "AAA", MON, MON)
