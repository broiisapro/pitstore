"""Adjusted prices. Every expected number is worked out here, from the raw closes."""

from collections.abc import Sequence
from datetime import UTC, date, datetime, time, timedelta
from math import prod
from typing import Any

import polars as pl
import pyarrow as pa
import pyarrow.compute as pc
import pytest
from hypothesis import given, settings

from pitstore.calendars import trading_calendar
from pitstore.corpactions import adjusted_closes, total_return_index
from pitstore.interfaces import AsOfView
from pitstore.model import SCHEMA
from pitstore.synthetic import events, generate
from pitstore.testing import MemoryView, questions, store_rows

# A week without holidays, and the Monday after it.
MON, TUE, WED, THU, FRI = (date(2018, 6, day) for day in (4, 5, 6, 7, 8))
NEXT_MON = date(2018, 6, 11)


def evening(day: date) -> datetime:
    """18:00 in New York in summer, when the day's close becomes known."""
    return datetime.combine(day, time(22), UTC)


def row(
    field: str,
    value: float | None,
    day: date,
    known_at: datetime | None = None,
    entity: str = "AAA",
) -> dict[str, Any]:
    return {
        "entity_id": entity,
        "field": field,
        "value": value,
        "valid_from": day,
        "valid_to": None,
        "known_at": known_at or evening(day),
        "source": "synthetic",
        "ingest_id": "000001-synthetic-00000000",
    }


def closes(prices: dict[date, float], entity: str = "AAA") -> list[dict[str, Any]]:
    return [row("close", price, day, entity=entity) for day, price in prices.items()]


def view(asof: datetime, *rows: dict[str, Any]) -> MemoryView:
    return MemoryView(pa.Table.from_pylist(list(rows), SCHEMA), asof)


def adjusted(seen: AsOfView, start: date = MON, end: date = NEXT_MON) -> dict[date, float | None]:
    frame = adjusted_closes(seen, ["AAA"], start, end)
    return dict(zip(frame["session"], frame["close_adj"], strict=True))


def test_split_announced_after_asof_does_not_adjust_history() -> None:
    rows = [
        *closes({MON: 100.0, TUE: 104.0, WED: 26.0, THU: 27.0}),
        row("split", 4.0, WED, known_at=evening(TUE) + timedelta(hours=1)),
    ]
    # On Tuesday evening nobody knows of the split, so nothing is adjusted.
    assert adjusted(view(evening(TUE), *rows)) == {MON: 100.0, TUE: 104.0}
    # Two days later everybody does: 100 / 4 and 104 / 4.
    assert adjusted(view(evening(THU), *rows)) == {MON: 25.0, TUE: 26.0, WED: 26.0, THU: 27.0}


def test_split_that_became_known_after_its_ex_date() -> None:
    # The price has already fallen, but at this moment there's no known reason for it.
    rows = [*closes({TUE: 104.0, WED: 26.0}), row("split", 4.0, WED, known_at=evening(THU))]
    assert adjusted(view(evening(WED), *rows)) == {MON: None, TUE: 104.0, WED: 26.0}
    assert adjusted(view(evening(THU), *rows)) == {MON: None, TUE: 26.0, WED: 26.0}


def test_dividend_adjustment_factor_matches_hand_calc() -> None:
    rows = [
        *closes({MON: 50.0, TUE: 40.0, WED: 39.5, THU: 41.0}),
        row("dividend", 0.5, WED, known_at=evening(MON)),
    ]
    # The session before the ex-date is Tuesday: 1 - 0.50 / 40 = 0.9875.
    # Wednesday's own close would give 1 - 0.50 / 39.5 = 0.98734, which is wrong.
    seen = adjusted(view(evening(THU), *rows))
    assert seen[MON] == pytest.approx(50.0 * 0.9875, rel=1e-15)  # 49.375
    assert seen[TUE] == pytest.approx(39.5, rel=1e-15)
    assert (seen[WED], seen[THU]) == (39.5, 41.0)


def test_dividend_after_a_holiday_uses_the_session_before_it() -> None:
    # Independence Day 2018 was a Wednesday, so the session before Thursday is Tuesday.
    third, fifth = date(2018, 7, 3), date(2018, 7, 5)
    rows = [*closes({third: 80.0, fifth: 79.0}), row("dividend", 1.0, fifth)]
    seen = adjusted(view(evening(fifth), *rows), third, fifth)
    assert seen == {third: pytest.approx(80.0 * (1 - 1 / 80)), fifth: 79.0}


def test_split_and_dividend_on_one_day() -> None:
    rows = [
        *closes({MON: 100.0, TUE: 102.0, WED: 50.5}),
        row("split", 2.0, WED, known_at=evening(TUE)),
        row("dividend", 0.5, WED, known_at=evening(TUE)),
    ]
    # The dividend is per new share, so one old share got 1.00: 1 - 0.50 x 2 / 102 = 101 / 102.
    # The split gives 1 / 2. Monday is 100 x 101 / 204 and Tuesday 102 x 101 / 204 = 50.5.
    seen = adjusted(view(evening(WED), *rows))
    assert seen == {MON: pytest.approx(10100 / 204), TUE: pytest.approx(50.5), WED: 50.5}


def test_factors_multiply_back_through_time() -> None:
    rows = [
        *closes({MON: 120.0, TUE: 60.0, WED: 50.0, THU: 49.0, FRI: 24.0}),
        row("split", 2.0, TUE, known_at=evening(MON)),
        row("dividend", 1.0, THU, known_at=evening(MON)),
        row("split", 2.0, FRI, known_at=evening(MON)),
    ]
    # The dividend's factor is 1 - 1 / 50 = 0.98, on the raw close and not the adjusted one.
    assert adjusted(view(evening(FRI), *rows)) == {
        MON: pytest.approx(120 * 0.5 * 0.98 * 0.5),  # 29.4
        TUE: pytest.approx(60 * 0.98 * 0.5),  # 29.4
        WED: pytest.approx(50 * 0.98 * 0.5),  # 24.5
        THU: 24.5,
        FRI: 24.0,
    }


def test_announced_split_whose_ex_date_has_not_come() -> None:
    rows = [*closes({MON: 100.0, TUE: 104.0}), row("split", 4.0, WED, known_at=evening(MON))]
    assert adjusted(view(evening(TUE), *rows)) == {MON: 100.0, TUE: 104.0}
    # On the ex-date itself, before the close is out, the newest close is still Tuesday's.
    assert adjusted(view(evening(WED), *rows)) == {MON: 100.0, TUE: 104.0}


def test_cancelled_and_corrected_split() -> None:
    rows = [
        *closes({MON: 100.0, TUE: 104.0, WED: 103.0}),
        row("split", 4.0, TUE, known_at=evening(MON)),
        row("split", None, TUE, known_at=evening(WED)),
    ]
    assert adjusted(view(evening(TUE), *rows)) == {MON: 25.0, TUE: 104.0}
    assert adjusted(view(evening(WED), *rows)) == {MON: 100.0, TUE: 104.0, WED: 103.0}
    corrected = [*rows[:-1], row("split", 5.0, TUE, known_at=evening(WED))]
    assert adjusted(view(evening(WED), *corrected))[MON] == pytest.approx(20.0)


def test_missing_price_is_a_row_without_a_value() -> None:
    rows = [*closes({MON: 100.0, WED: 26.0}), row("split", 4.0, WED, known_at=evening(MON))]
    assert adjusted(view(evening(WED), *rows)) == {MON: 25.0, TUE: None, WED: 26.0}
    # A dividend needs Tuesday's close. Without it no earlier price can be adjusted.
    rows = [*closes({MON: 100.0, WED: 99.0}), row("dividend", 1.0, WED, known_at=evening(MON))]
    assert adjusted(view(evening(WED), *rows)) == {MON: None, TUE: None, WED: 99.0}


def test_withdrawn_newest_close_is_not_replaced_by_an_older_one() -> None:
    rows = [*closes({MON: 100.0, TUE: 104.0}), row("close", None, TUE, known_at=evening(WED))]
    assert adjusted(view(evening(WED), *rows)) == {MON: 100.0, TUE: None}


@pytest.mark.parametrize(
    ("field", "value"), [("dividend", 100.0), ("dividend", 120.0), ("split", 0.0), ("split", -2.0)]
)
def test_an_impossible_action_gives_no_value(field: str, value: float) -> None:
    # A dividend of the whole price or more, or a split into no shares: no price before it
    # can be compared with one after it.
    rows = [*closes({MON: 90.0, TUE: 100.0, WED: 1.0}), row(field, value, WED)]
    assert adjusted(view(evening(WED), *rows)) == {MON: None, TUE: None, WED: 1.0}


def test_range_is_cut_and_later_actions_still_count() -> None:
    rows = [
        *closes({MON: 120.0, TUE: 60.0, WED: 50.0, THU: 49.0, FRI: 24.0}),
        row("dividend", 1.0, THU, known_at=evening(MON)),
        row("split", 2.0, FRI, known_at=evening(MON)),
    ]
    seen = view(evening(FRI), *rows)
    whole = adjusted(seen)
    assert list(whole) == [MON, TUE, WED, THU, FRI]  # not the Monday after the newest close
    assert adjusted(seen, TUE, WED) == {TUE: whole[TUE], WED: whole[WED]}
    saturday, sunday = date(2018, 6, 9), date(2018, 6, 10)
    assert adjusted(seen, date(2018, 6, 2), MON) == {MON: whole[MON]}
    assert adjusted(seen, saturday, sunday) == {}
    assert adjusted(seen, NEXT_MON, NEXT_MON) == {}
    assert adjusted(seen, WED, TUE) == {}


def test_each_entity_has_its_own_actions_and_newest_close() -> None:
    rows = [
        *closes({MON: 10.0, TUE: 11.0}, "GONE"),  # stopped trading before its split
        row("split", 2.0, WED, known_at=evening(MON), entity="GONE"),
        *closes({MON: 100.0, TUE: 50.0, WED: 51.0}, "AAA"),
        row("split", 2.0, TUE, known_at=evening(MON)),
    ]
    frame = adjusted_closes(view(evening(WED), *rows), ["GONE", "NONE", "AAA"], MON, WED)
    assert frame.rows() == [
        ("AAA", MON, 100.0, 50.0),
        ("AAA", TUE, 50.0, 50.0),
        ("AAA", WED, 51.0, 51.0),
        ("GONE", MON, 10.0, 10.0),
        ("GONE", TUE, 11.0, 11.0),
    ]


def test_sessions_are_those_of_the_exchange() -> None:
    # Monday 2 July 2018 was a session in New York and a holiday in Toronto.
    friday, monday, tuesday = date(2018, 6, 29), date(2018, 7, 2), date(2018, 7, 3)
    rows = [*closes({friday: 20.0, tuesday: 19.0}), row("dividend", 1.0, tuesday)]
    seen = view(evening(tuesday), *rows)
    toronto = adjusted_closes(seen, ["AAA"], friday, tuesday, exchange="XTSE")
    assert toronto["session"].to_list() == [friday, tuesday]
    assert toronto["close_adj"].to_list() == [pytest.approx(19.0), 19.0]
    assert adjusted(seen, friday, tuesday) == {friday: None, monday: None, tuesday: 19.0}


def test_total_return_index() -> None:
    rows = [
        *closes({MON: 50.0, TUE: 40.0, WED: 39.5, THU: 41.0}),
        row("dividend", 0.5, WED, known_at=evening(MON)),
    ]
    seen = view(evening(THU), *rows)
    frame = total_return_index(seen, ["AAA"], TUE, THU)
    # Buying on Tuesday at 40 and getting 0.50 back: 39.5 / 39.5 on Wednesday, then 41 / 39.5.
    assert frame["session"].to_list() == [TUE, WED, THU]
    assert frame["tr_index"].to_list() == [1.0, pytest.approx(1.0), pytest.approx(41 / 39.5)]
    # Without a price on the first session of the range there's nothing to measure from.
    before = total_return_index(seen, ["AAA"], date(2018, 6, 1), THU)
    assert before["tr_index"].to_list() == [None] * 5


def test_nothing_known_gives_typed_empty_frames() -> None:
    seen = view(evening(MON), *closes({TUE: 1.0}))
    for entities in (["AAA"], []):
        frame = adjusted_closes(seen, entities, MON, TUE)
        assert frame.is_empty()
        assert dict(frame.schema) == {
            "entity_id": pl.String(),
            "session": pl.Date(),
            "close": pl.Float64(),
            "close_adj": pl.Float64(),
        }
        index = total_return_index(seen, entities, MON, TUE)
        assert dict(index.schema) == {
            "entity_id": pl.String(),
            "session": pl.Date(),
            "tr_index": pl.Float64(),
        }


def by_the_formula(
    seen: AsOfView, entities: Sequence[str], start: date, end: date
) -> list[tuple[str, date, float | None]]:
    """The definition word by word: one session at a time, one factor at a time."""
    calendar = trading_calendar()
    answer: list[tuple[str, date, float | None]] = []
    for entity in sorted(set(entities)):
        history = seen.history([entity], ["close"], date(2018, 1, 2), date(2018, 12, 31))
        if history.is_empty():
            continue
        close = dict(zip(history["valid_from"], history["value"], strict=True))
        newest = calendar.on_or_before(max(close))
        actions = seen.actions([entity]).to_dicts()
        ratios = {one["ex_date"]: one["value"] for one in actions if one["kind"] == "split"}

        def factor(
            action: dict[str, Any], close: dict[date, Any] = close, ratios: dict[Any, Any] = ratios
        ) -> float | None:
            if action["kind"] == "split":
                return 1 / float(action["value"])
            before = close.get(calendar.on_or_before(action["ex_date"] - timedelta(days=1)))
            if before is None:
                return None
            paid = float(action["value"]) * ratios.get(action["ex_date"], 1.0)
            return 1 - paid / before if paid < before else None

        for session in calendar.between(start, min(end, newest)):
            factors = [factor(one) for one in actions if session < one["ex_date"] <= newest]
            known = [one for one in factors if one is not None]
            price = close.get(session)
            missing = price is None or len(known) < len(factors)
            answer.append((entity, session, None if missing else price * prod(known)))
    return answer


@settings(max_examples=300, deadline=None)
@given(questions())
def test_random_rows_match_the_formula(question: tuple[pa.Table, datetime]) -> None:
    table, asof = question
    seen = MemoryView(table, asof)
    entities = ["AAA", "BBB", "CCC"]
    span = (date(2018, 3, 8), date(2018, 3, 14))
    found = adjusted_closes(seen, entities, *span).select("entity_id", "session", "close_adj")
    wanted = by_the_formula(seen, entities, *span)
    assert [line[:2] for line in found.rows()] == [line[:2] for line in wanted]
    assert [line[2] for line in found.rows()] == [
        None if value is None else pytest.approx(value, rel=1e-12) for _, _, value in wanted
    ]


@settings(max_examples=100, deadline=None)
@given(questions())
def test_rows_known_later_never_change_a_result(question: tuple[pa.Table, datetime]) -> None:
    table, asof = question
    known = table.filter(
        pc.less_equal(table["known_at"], pa.scalar(asof, pa.timestamp("us", "UTC")))
    )
    span = (["AAA", "BBB", "CCC"], date(2018, 3, 8), date(2018, 3, 14))
    everything = adjusted_closes(MemoryView(table, asof), *span)
    assert everything.equals(adjusted_closes(MemoryView(known, asof), *span))


@pytest.mark.parametrize("kind", ["split_known_early", "split_known_late", "split_and_dividend"])
def test_the_traps_in_the_synthetic_data(kind: str) -> None:
    size = {"seed": 7, "entities": 20, "years": 15}
    trap = next(event for event in events(**size) if event.kind == kind)
    facts = trap.facts
    rows = store_rows(generate(**size))
    rows = rows.filter(pc.equal(rows["entity_id"], trap.entity_id))
    before, ex_date = facts["session_before"], facts["ex_date"]

    def price_before(asof: datetime) -> float | None:
        frame = adjusted_closes(MemoryView(rows, asof), [trap.entity_id], before, before)
        value: float | None = frame["close_adj"].item()
        return value

    # The evening before the ex-date the split is known, but prices are in old shares.
    known = datetime.combine(before, time(23), UTC)
    assert price_before(known) == facts["close_before"]
    payout = facts.get("dividend", 0.0) * facts["ratio"]
    after = datetime.combine(ex_date, time(23), UTC)
    wanted = (facts["close_before"] - payout) / facts["ratio"]
    assert price_before(after) == pytest.approx(wanted, rel=1e-12)
