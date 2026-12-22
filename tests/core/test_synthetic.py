"""Seeded data: the same everywhere, and every listed trap is really in the rows."""

from collections import Counter
from datetime import UTC, date, datetime, timedelta
from functools import cache
from pathlib import Path
from typing import Any

import exchange_calendars
import pyarrow as pa
import pyarrow.compute as pc
import pytest

from pitstore.model import SOURCE_SCHEMA, validate
from pitstore.parquet import rows_digest
from pitstore.synthetic import KINDS, LAST_DAY, Event, events, generate
from pitstore.testing import MemoryView, store_rows
from tests import golden

SEED, ENTITIES, YEARS = 7, 20, 3


@cache
def rows() -> pa.Table:
    return generate(SEED, ENTITIES, YEARS)


@cache
def listed() -> dict[str, Event]:
    found = {event.kind: event for event in events(SEED, ENTITIES, YEARS)}
    assert set(found) == set(KINDS)
    return found


@cache
def values(entity: str, field: str) -> list[dict[str, Any]]:
    chosen = pc.and_(pc.equal(rows()["entity_id"], entity), pc.equal(rows()["field"], field))
    found: list[dict[str, Any]] = rows().filter(chosen).to_pylist()
    return sorted(found, key=lambda row: (row["valid_from"], row["known_at"]))


def closes(entity: str) -> dict[date, float]:
    return {row["valid_from"]: row["value"] for row in values(entity, "close")}


def view(entity: str, asof: datetime) -> MemoryView:
    mine = rows().filter(pc.equal(rows()["entity_id"], entity))
    return MemoryView(store_rows(mine), asof)


def sessions() -> list[date]:
    calendar = exchange_calendars.get_calendar("XNYS", start="2016-12-01", end="2020-01-31")
    return [stamp.date() for stamp in calendar.sessions_in_range("2017-01-01", LAST_DAY)]


def test_golden_rows() -> None:
    assert rows_digest(rows()) == golden.expected()["synthetic"]


def test_rows_follow_the_rules_and_stay_in_the_past() -> None:
    validate(rows(), schema=SOURCE_SCHEMA)
    assert date(2019, 12, 31) == LAST_DAY
    assert pc.max(rows()["valid_from"]).as_py() == LAST_DAY
    assert pc.max(rows()["known_at"]).as_py() <= datetime(2020, 1, 1, 5, tzinfo=UTC)
    assert set(pc.unique(rows()["field"]).to_pylist()) == {
        "close", "volume", "split", "dividend", "shares_outstanding", "book_equity",
        "net_income_fy", "net_income_q", "fx_usdcad", "synth_all",
    }  # fmt: skip


def test_another_seed_gives_other_rows_and_the_same_seed_the_same() -> None:
    assert rows_digest(generate(SEED, 5, 2)) == rows_digest(generate(SEED, 5, 2))
    assert rows_digest(generate(SEED, 5, 2)) != rows_digest(generate(SEED + 1, 5, 2))


def test_more_entities_do_not_change_the_ones_that_were_there() -> None:
    few, many = generate(SEED, 5, 2), generate(SEED, 45, 2)
    names = pc.unique(few["entity_id"])
    assert rows_digest(many.filter(pc.is_in(many["entity_id"], names))) == rows_digest(few)


def test_prices_are_on_every_session_in_whole_cents() -> None:
    assert list(closes(listed()["restatement"].entity_id)) == sessions()
    prices = rows().filter(pc.equal(rows()["field"], "close"))["value"].to_pylist()
    assert all(price == round(price * 100) / 100 and price >= 1 for price in prices)


def test_a_year_of_income_is_the_sum_of_its_quarters() -> None:
    other = next(name for name in names() if name != listed()["restatement"].entity_id)
    quarters = {row["valid_from"]: row["value"] for row in values(other, "net_income_q")}
    years = values(other, "net_income_fy")
    assert years
    for row in years:
        year = row["valid_from"].year
        assert row["valid_to"] == date(year + 1, 1, 1)
        assert row["value"] == sum(quarters[date(year, month, 1)] for month in (1, 4, 7, 10))


def names() -> list[str]:
    return [f"SYN{number:06d}" for number in range(1, ENTITIES + 1)]


def test_every_trap_comes_once_in_every_twenty_entities() -> None:
    assert Counter(event.kind for event in events(1, 20, 2)) == dict.fromkeys(KINDS, 1)
    assert Counter(event.kind for event in events(1, 60, 2)) == dict.fromkeys(KINDS, 3)
    for event in events(1, 60, 2):
        assert event.entity_id in event.text


def test_restatement() -> None:
    event = listed()["restatement"]
    facts = event.facts
    first, second = [
        row for row in values(event.entity_id, "net_income_fy")
        if row["valid_from"] == facts["valid_from"]
    ]  # fmt: skip
    assert (first["value"], first["known_at"]) == (facts["first_value"], facts["first_known_at"])
    assert (second["value"], second["known_at"]) == (facts["new_value"], facts["new_known_at"])
    assert first["value"] != second["value"]
    assert timedelta(days=100) < second["known_at"] - first["known_at"] < timedelta(days=250)
    # It's still the newest year when it's restated, so the newest value changes.
    instant = timedelta(microseconds=1)
    before = view(event.entity_id, second["known_at"] - instant)
    after = view(event.entity_id, second["known_at"])
    assert before.latest([event.entity_id], ["net_income_fy"])["value"][0] == first["value"]
    assert after.latest([event.entity_id], ["net_income_fy"])["value"][0] == second["value"]


@pytest.mark.parametrize("kind", ["split_known_early", "split_known_late"])
def test_splits(kind: str) -> None:
    event = listed()[kind]
    facts = event.facts
    (split,) = values(event.entity_id, "split")
    assert (split["value"], split["valid_from"]) == (facts["ratio"], facts["ex_date"])
    assert split["known_at"] == facts["known_at"]
    price = closes(event.entity_id)
    days = sorted(price)
    before = days[days.index(facts["ex_date"]) - 1]
    assert (before, price[before]) == (facts["session_before"], facts["close_before"])
    assert price[facts["ex_date"]] == facts["close_on_ex_date"]
    # The raw price falls by about the ratio.
    assert 0.8 < facts["close_on_ex_date"] * facts["ratio"] / facts["close_before"] < 1.25
    notice = facts["ex_date"] - facts["known_at"].date()
    if kind == "split_known_early":
        assert notice > timedelta(days=45)
    else:
        assert timedelta(0) < notice < timedelta(days=8)
        assert facts["asof"] < facts["known_at"]
        assert view(event.entity_id, facts["asof"]).actions([event.entity_id]).is_empty()


def test_split_and_dividend_on_one_day() -> None:
    event = listed()["split_and_dividend"]
    facts = event.facts
    (split,) = values(event.entity_id, "split")
    (dividend,) = values(event.entity_id, "dividend")
    assert split["valid_from"] == dividend["valid_from"] == facts["ex_date"]
    assert (split["value"], dividend["value"]) == (facts["ratio"], facts["dividend"])
    assert split["known_at"] == dividend["known_at"] == facts["known_at"]
    assert closes(event.entity_id)[facts["session_before"]] == facts["close_before"]


def test_delisting() -> None:
    event = listed()["delisting"]
    facts = event.facts
    assert max(closes(event.entity_id)) == facts["last_session"]
    joined, left = values(event.entity_id, "synth_all")
    assert (joined["value"], joined["valid_to"]) == (1.0, None)
    assert (left["value"], left["valid_from"]) == (1.0, joined["valid_from"])
    assert left["valid_to"] == facts["left_on"] > facts["last_session"]
    assert left["known_at"] == facts["known_at"] > joined["known_at"]
    for field in ("dividend", "book_equity", "net_income_q", "volume"):
        for row in values(event.entity_id, field):
            assert row["known_at"].date() <= facts["left_on"]
    last = datetime.combine(facts["last_session"], datetime.min.time(), UTC) + timedelta(hours=20)
    assert view(event.entity_id, last).members("synth_all") == [event.entity_id]
    assert view(event.entity_id, last + timedelta(days=1)).members("synth_all") == []


def test_withdrawn_value() -> None:
    event = listed()["withdrawal"]
    facts = event.facts
    first, gone = [
        row for row in values(event.entity_id, "book_equity")
        if row["valid_from"] == facts["valid_from"]
    ]  # fmt: skip
    assert (first["value"], first["known_at"]) == (facts["first_value"], facts["first_known_at"])
    assert (gone["value"], gone["known_at"]) == (None, facts["withdrawn_at"])
    seen = view(event.entity_id, facts["withdrawn_at"])
    assert seen.latest([event.entity_id], ["book_equity"])["value"].to_list() == [None]


def test_missing_price() -> None:
    event = listed()["missing_price"]
    assert set(sessions()) - set(closes(event.entity_id)) == {event.facts["session"]}
    volume = {row["valid_from"] for row in values(event.entity_id, "volume")}
    assert event.facts["session"] not in volume


def test_share_count_from_before_a_split() -> None:
    event = listed()["shares_before_split"]
    facts = event.facts
    seen = view(event.entity_id, facts["asof"])
    shares = seen.latest([event.entity_id], ["shares_outstanding"]).to_dicts()[0]
    close = seen.latest([event.entity_id], ["close"]).to_dicts()[0]
    (split,) = seen.actions([event.entity_id]).to_dicts()
    assert (shares["value"], shares["valid_from"]) == (facts["shares"], facts["shares_date"])
    assert (split["value"], split["ex_date"]) == (facts["ratio"], facts["ex_date"])
    assert (close["value"], close["valid_from"]) == (facts["close"], facts["session"])
    assert facts["shares_date"] < facts["ex_date"] <= facts["session"]
    later = [
        row["value"] for row in values(event.entity_id, "shares_outstanding")
        if row["valid_from"] >= facts["ex_date"]
    ]  # fmt: skip
    assert 0.9 < later[0] / (facts["shares"] * facts["ratio"]) < 1.1


def test_only_listed_splits_exist() -> None:
    splits = rows().filter(pc.equal(rows()["field"], "split"))["entity_id"].to_pylist()
    kinds = ("split_known_early", "split_known_late", "split_and_dividend", "shares_before_split")
    assert sorted(splits) == sorted(listed()[kind].entity_id for kind in kinds)


@pytest.mark.parametrize(("entities", "years"), [(0, 5), (1_000_000, 5), (20, 1), (20, 51)])
def test_sizes_that_make_no_sense(entities: int, years: int) -> None:
    with pytest.raises(ValueError, match=r"entities|years"):
        generate(1, entities, years)


def test_the_documented_output_is_real() -> None:
    page = (Path(__file__).parents[2] / "docs" / "synthetic.md").read_text()
    shown = page.split("```text\n")[1].split("```")[0].splitlines()
    assert shown == [event.text for event in events(7, 20, 15)]
