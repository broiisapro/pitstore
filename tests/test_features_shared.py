"""Features asked for together read everything once and give the same bits as one by one."""

from collections import Counter
from collections.abc import Sequence
from datetime import date, datetime
from typing import Any

import polars as pl
import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from pitstore.calendars import trading_calendar
from pitstore.errors import UndeclaredInput
from pitstore.features import evaluate, evaluate_history, history_names, panel
from pitstore.interfaces import AsOfView
from pitstore.registry import REGISTRY
from pitstore.testing import MemoryView
from tests.test_features import evening, row, series, view
from tests.test_features_random import DAYS, Rows, markets

NAMES = REGISTRY.names()
ENTITIES = ["AAA", "BBB", "NOBODY"]


class CountingView:
    """Counts every field and kind of question that goes through."""

    def __init__(self, seen: AsOfView) -> None:
        self._seen = seen
        self.reads: Counter[tuple[str, str]] = Counter()
        self.spans: dict[str, tuple[date, date]] = {}

    @property
    def asof(self) -> datetime:
        return self._seen.asof

    @property
    def snapshot_id(self) -> str:
        return self._seen.snapshot_id

    def latest(
        self, entities: Sequence[str], fields: Sequence[str], *, lookback: int | None = None
    ) -> pl.DataFrame:
        self.reads.update(("latest", field) for field in fields)
        return self._seen.latest(entities, fields, lookback=lookback)

    def history(
        self, entities: Sequence[str], fields: Sequence[str], start: date, end: date
    ) -> pl.DataFrame:
        self.reads.update(("history", field) for field in fields)
        self.spans.update(dict.fromkeys(fields, (start, end)))
        return self._seen.history(entities, fields, start, end)

    def actions(self, entities: Sequence[str]) -> pl.DataFrame:
        self.reads["actions", ""] += 1
        return self._seen.actions(entities)

    def members(self, universe: str) -> list[str]:
        return self._seen.members(universe)


def market() -> tuple[datetime, list[dict[str, Any]]]:
    """Two entities with 260 sessions, one of them gone for a week, and all the rest."""
    days, filed = DAYS[-260:], evening(date(2018, 11, 5))
    rows: list[dict[str, Any]] = []
    for entity, traded in (("AAA", days), ("BBB", days[:-5])):
        rows += series("close", traded, [50.0 + n % 7 for n in range(len(traded))], entity)
        rows += series("volume", traded, [100.0 + n % 3 for n in range(len(traded))], entity)
        for field in ("shares_outstanding", "book_equity"):
            rows.append(row(field, 1000.0, date(2018, 9, 30), filed, entity))
        year = date(2017, 1, 1), date(2018, 1, 1)
        rows.append(row("net_income_fy", 70.0, year[0], filed, entity, valid_to=year[1]))
        rows.append(row("dividend", 0.5, days[-30], evening(days[-40]), entity))
        rows.append(row("split", 2.0, days[-12], evening(days[-40]), entity))
    rows.append(row("fx_usdcad", 1.31, days[-1], entity="USDCAD"))
    return evening(days[-1]), rows


def test_all_ten_together_read_every_field_once(monkeypatch: pytest.MonkeyPatch) -> None:
    asof, rows = market()
    adjusted: list[int] = []

    def counting(*args: Any) -> pl.DataFrame:
        adjusted.append(1)
        return real(*args)

    real = panel.adjust
    monkeypatch.setattr(panel, "adjust", counting)
    seen = CountingView(view(asof, *rows))
    answer = evaluate(NAMES, seen, ENTITIES)
    assert answer.null_count().sum_horizontal().item() == len(NAMES) - 1  # only NOBODY's
    assert seen.reads == {
        ("latest", "close"): 1,
        ("latest", "shares_outstanding"): 1,
        ("latest", "book_equity"): 1,
        ("latest", "net_income_fy"): 1,
        ("latest", "fx_usdcad"): 1,
        ("history", "close"): 1,
        ("history", "volume"): 1,
        ("actions", ""): 1,
    }
    assert len(adjusted) == 1
    # Closes go back as far as the longest return needs, volumes only 20 sessions. The first
    # to look back is BBB, whose newest close is five sessions older.
    calendar = trading_calendar()
    oldest = calendar.back(DAYS[-1], 5)
    assert seen.spans["close"] == (calendar.back(oldest, 252), DAYS[-1])
    assert seen.spans["volume"] == (calendar.back(oldest, 20), DAYS[-1])


def test_only_what_is_needed_is_read() -> None:
    asof, rows = market()

    def reads(*names: str) -> set[tuple[str, str]]:
        seen = CountingView(view(asof, *rows))
        evaluate(names, seen, ENTITIES)
        assert set(seen.reads.values()) <= {1}
        return set(seen.reads)

    close = {("latest", "close"), ("history", "close")}
    assert reads("fx_usdcad") == {("latest", "fx_usdcad")}
    assert reads("dollar_volume_21d") == close | {("history", "volume")}
    assert reads("ret_1d", "vol_63d") == close | {("actions", "")}
    shares = ("latest", "shares_outstanding")
    assert reads("mkt_cap") == close | {("actions", ""), shares}
    assert reads("mkt_cap", "ret_1d") == close | {("actions", ""), shares}


@settings(max_examples=40, deadline=None)
@given(markets(), st.permutations(NAMES), st.integers(1, len(NAMES)))
def test_together_and_one_by_one_are_the_same_bits(
    drawn: tuple[Rows, int], shuffled: list[str], count: int
) -> None:
    rows, asked = drawn
    names = shuffled[:count]
    # A second entity that stopped trading earlier, so the two count from different sessions.
    other = [
        one | {"entity_id": "BBB"}
        for one in rows
        if one["entity_id"] == "AAA" and one["valid_from"] <= DAYS[asked - 3]
    ]
    seen = view(evening(DAYS[asked]), *rows, *other)
    together = evaluate(names, seen, ENTITIES)
    assert together.columns == ["entity_id", *names]
    for name in names:
        assert together.select("entity_id", name).equals(evaluate([name], seen, ENTITIES)), name
        # The feature called by itself, without `evaluate`, is held to its inputs by its view.
        alone = REGISTRY.get(name)(seen, ENTITIES)
        assert together[name].rename("value").equals(alone["value"]), name


def test_a_feature_cannot_use_what_only_its_neighbour_declared() -> None:
    asof, rows = market()
    seen: MemoryView = view(asof, *rows)

    def reads_volume(shared: panel.Panel) -> panel.Matrix:
        return shared.raw("volume")

    def reads_everything_adjusted(shared: panel.Panel) -> panel.Matrix:
        return shared.close_adj

    def reads_book(shared: panel.Panel) -> panel.Matrix:
        shared.reported("book_equity")
        return shared.raw("close")

    honest = panel.FORMULAS["dollar_volume_21d"]
    neighbours = [honest, panel.FORMULAS["ret_1d"], panel.FORMULAS["book_to_market"]]
    for function, inputs, missing in (
        (reads_volume, ("close",), "volume"),
        (reads_everything_adjusted, ("close", "split"), "dividend"),
        (reads_book, ("close",), "book_equity"),
    ):
        nosy = panel.Formula("nosy", inputs, 0, function)
        reads = panel.recent(seen, ENTITIES, [*neighbours, nosy])
        with pytest.raises(UndeclaredInput, match=f"nosy reads {missing} undeclared"):
            function(reads.panel(nosy))


def test_a_series_reads_every_field_once() -> None:
    asof, rows = market()
    for name in history_names():
        seen = CountingView(view(asof, *rows))
        evaluate_history(name, seen, "AAA", DAYS[-9], DAYS[-1])
        assert set(seen.reads.values()) == {1}, name
