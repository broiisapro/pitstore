"""Market value and what's divided by it, worked out by hand, and the page that defines them."""

import re
from datetime import date, timedelta
from pathlib import Path
from typing import Any

import pyarrow.compute as pc
import pytest

from pitstore.features import evaluate, history_names
from pitstore.registry import REGISTRY
from pitstore.synthetic import events, generate
from pitstore.testing import MemoryView, store_rows
from tests.test_features import evening, row, series, value, view

MARCH_31, MAY_1, MAY_10 = date(2018, 3, 31), date(2018, 5, 1), date(2018, 5, 10)
TUE, WED, THU, FRI = (date(2018, 6, day) for day in (5, 6, 7, 8))


def company(shares: float | None = 1000.0, **reports: float | None) -> list[dict[str, Any]]:
    """1,000 shares on 31 March, filed on 10 May. The price is 100, then 25 after a split."""
    income = reports.pop("net_income_fy", None)
    rows = [
        row("shares_outstanding", shares, MARCH_31, known_at=evening(MAY_10)),
        *series("close", [TUE, WED, THU], [100.0, 25.5, 25.0]),
        *[row(field, value, MARCH_31, evening(MAY_10)) for field, value in reports.items()],
    ]
    if income is not None:
        year = date(2017, 1, 1), date(2018, 1, 1)
        rows.append(row("net_income_fy", income, year[0], evening(MAY_1), valid_to=year[1]))
    return rows


SPLIT = row("split", 4.0, WED, known_at=evening(MAY_1))


def test_mkt_cap_with_a_split_between_the_share_count_and_the_price() -> None:
    rows = [*company(), SPLIT]
    # On Tuesday 1,000 shares at 100. From Wednesday each is four: 4,000 at 25.50, then 25.
    assert value("mkt_cap", view(evening(TUE), *rows)) == 100_000.0
    assert value("mkt_cap", view(evening(WED), *rows)) == 102_000.0
    assert value("mkt_cap", view(evening(THU), *rows)) == 100_000.0


def test_mkt_cap_with_a_split_the_share_count_already_has() -> None:
    # Counted on the ex-date itself or later, the shares are new ones: 4,000 at 25.
    for counted in (WED, THU):
        newer = row("shares_outstanding", 4000.0, counted, known_at=evening(THU))
        assert value("mkt_cap", view(evening(THU), *company(), SPLIT, newer)) == 100_000.0


def test_mkt_cap_with_two_splits_and_one_still_to_come() -> None:
    rows = [
        *company(),
        row("split", 2.0, date(2018, 4, 16), known_at=evening(MARCH_31)),
        SPLIT,
        row("split", 10.0, FRI, known_at=evening(MAY_1)),
        row("dividend", 1.0, WED, known_at=evening(MAY_1)),  # changes no share count
    ]
    # 1,000 x 2 x 4 = 8,000 shares at 25. Friday's split hasn't happened.
    assert value("mkt_cap", view(evening(THU), *rows)) == 200_000.0


def test_ratios_to_market_cap() -> None:
    rows = [*company(book_equity=40_000.0, net_income_fy=5_000.0), SPLIT]
    seen = view(evening(THU), *rows)  # worth 100,000
    assert value("book_to_market", seen) == pytest.approx(0.4)
    assert value("earnings_yield", seen) == pytest.approx(0.05)
    # More debt than assets, and a loss: both stay negative.
    rows = [*company(book_equity=-20_000.0, net_income_fy=-1_000.0), SPLIT]
    seen = view(evening(THU), *rows)
    assert value("book_to_market", seen) == pytest.approx(-0.2)
    assert value("earnings_yield", seen) == pytest.approx(-0.01)


@pytest.mark.parametrize("shares", [0.0, -5.0, None])
def test_a_market_cap_that_is_not_positive_gives_null(shares: float | None) -> None:
    rows = company(shares, book_equity=40_000.0, net_income_fy=5_000.0)
    names = ["mkt_cap", "book_to_market", "earnings_yield"]
    assert evaluate(names, view(evening(THU), *rows), ["AAA"]).row(0) == ("AAA", None, None, None)


def test_anything_missing_gives_null() -> None:
    names = ["mkt_cap", "book_to_market", "earnings_yield"]

    def answer(*rows: dict[str, Any]) -> tuple[Any, ...]:
        return evaluate(names, view(evening(THU), *rows), ["AAA"]).row(0)[1:]

    assert answer(*company()) == (25_000.0, None, None)
    assert answer(*company(book_equity=5_000.0)) == (25_000.0, pytest.approx(0.2), None)
    no_price = [one for one in company(book_equity=1.0) if one["field"] != "close"]
    assert answer(*no_price) == (None, None, None)
    no_shares = company(book_equity=1.0)[1:]
    assert answer(*no_shares) == (None, None, None)
    # The newest close was withdrawn, so there's no price now.
    gone = row("close", None, THU, known_at=evening(THU) - timedelta(minutes=1))
    kept = [one for one in company() if one["valid_from"] != THU]
    assert answer(*kept, gone) == (None, None, None)
    # Nobody can say what shares became in a split into none.
    assert answer(*company(), row("split", 0.0, WED)) == (None, None, None)


def test_a_report_counts_from_when_it_was_filed() -> None:
    later = row("book_equity", 99_000.0, date(2018, 5, 31), known_at=evening(FRI))
    rows = [*company(book_equity=5_000.0), later]
    assert value("book_to_market", view(evening(THU), *rows)) == pytest.approx(0.2)
    assert value("book_to_market", view(evening(FRI), *rows)) == pytest.approx(3.96)


def test_the_share_count_trap_in_the_synthetic_data() -> None:
    size = {"seed": 7, "entities": 20, "years": 15}
    trap = next(event for event in events(**size) if event.kind == "shares_before_split")
    rows = store_rows(generate(**size))
    seen = MemoryView(rows.filter(pc.equal(rows["entity_id"], trap.entity_id)), trap.facts["asof"])
    worth = trap.facts["shares"] * trap.facts["ratio"] * trap.facts["close"]
    assert value("mkt_cap", seen, trap.entity_id) == pytest.approx(worth, rel=1e-12)


def test_the_page_lists_every_feature_with_its_inputs() -> None:
    page = (Path(__file__).parents[1] / "docs" / "features.md").read_text()
    listed = {}
    for line in page.split("## The ten features\n", 1)[1].split("\n## ", 1)[0].splitlines():
        if match := re.match(r"\| `(\w+)` \|", line):
            _name, _definition, inputs, history = line.strip("|").split("|")
            listed[match[1]] = (set(re.findall(r"`(\w+)`", inputs)), history.strip())
    wanted = {
        name: (set(REGISTRY.get(name).inputs), "yes" if name in history_names() else "no")
        for name in REGISTRY.names()
    }
    assert len(wanted) == 10
    assert listed == wanted
