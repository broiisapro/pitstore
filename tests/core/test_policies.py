"""When each source's data counts as known, checked against times worked out by hand."""

import tomllib
from datetime import UTC, date, datetime, timedelta, timezone
from pathlib import Path

import pytest

from pitstore.errors import NaiveTime, PolicyError
from pitstore.policies import Policies, config_file, known_at_for, new_york_day, to_utc

ROOT = Path(__file__).parents[2]


def utc(*parts: int) -> datetime:
    return datetime(*parts, tzinfo=UTC)  # type: ignore[arg-type,misc]


@pytest.mark.parametrize("exchange", ["XNYS", "XTSE"])
def test_synthetic_prices_are_known_at_six_in_the_evening_where_the_exchange_is(
    exchange: str,
) -> None:
    winter = known_at_for("synthetic", "price", day=date(2018, 1, 16), exchange=exchange)
    summer = known_at_for("synthetic", "price", day=date(2018, 7, 16), exchange=exchange)
    assert winter == utc(2018, 1, 16, 23)
    assert summer == utc(2018, 7, 16, 22)
    assert winter.tzinfo is UTC


def test_tiingo_prices_are_known_when_exchanges_stop_correcting_them() -> None:
    # 20:00 in New York is already the next day in UTC.
    assert known_at_for("tiingo", "price", day=date(2018, 1, 16)) == utc(2018, 1, 17, 1)
    assert known_at_for("tiingo", "price", day=date(2018, 7, 16)) == utc(2018, 7, 17, 0)


def test_prices_follow_the_clock_change_from_one_session_to_the_next() -> None:
    # Clocks went forward on Sunday 11 March 2018 and back on Sunday 4 November.
    assert known_at_for("synthetic", "price", day=date(2018, 3, 9)) == utc(2018, 3, 9, 23)
    assert known_at_for("synthetic", "price", day=date(2018, 3, 12)) == utc(2018, 3, 12, 22)
    assert known_at_for("synthetic", "price", day=date(2018, 11, 2)) == utc(2018, 11, 2, 22)
    assert known_at_for("synthetic", "price", day=date(2018, 11, 5)) == utc(2018, 11, 5, 23)


def test_exchange_rates_are_known_at_half_past_four_in_new_york() -> None:
    assert known_at_for("boc", "fx", day=date(2018, 1, 16)) == utc(2018, 1, 16, 21, 30)
    assert known_at_for("boc", "fx", day=date(2018, 7, 16)) == utc(2018, 7, 16, 20, 30)


def test_tiingo_actions_are_known_when_the_ex_date_opens() -> None:
    assert known_at_for("tiingo", "events", day=date(2020, 8, 31)) == utc(2020, 8, 31, 13, 30)
    assert known_at_for("tiingo", "events", day=date(2020, 2, 7)) == utc(2020, 2, 7, 14, 30)


def test_filings_are_known_when_accepted_new_york_time() -> None:
    accepted = datetime(2020, 1, 28, 16, 30, 12)  # noqa: DTZ001 - as the header has it
    assert known_at_for("sec", "fundamental", moment=accepted) == utc(2020, 1, 28, 21, 30, 12)
    accepted = datetime(2020, 7, 30, 16, 30, 12)  # noqa: DTZ001
    assert known_at_for("sec", "fundamental", moment=accepted) == utc(2020, 7, 30, 20, 30, 12)


def test_an_hour_that_happens_twice_takes_the_later_one() -> None:
    # 01:30 on 4 November 2018 came at 05:30 and again at 06:30 UTC.
    twice = datetime(2018, 11, 4, 1, 30)  # noqa: DTZ001
    assert known_at_for("sec", "fundamental", moment=twice) == utc(2018, 11, 4, 6, 30)
    assert known_at_for("sec", "fundamental", moment=twice.replace(fold=1)) == utc(
        2018, 11, 4, 6, 30
    )


def test_an_hour_that_never_happened_takes_the_later_reading() -> None:
    # 02:30 on 11 March 2018 doesn't exist: it is 06:30 or 07:30 UTC. Early would be lookahead.
    never = datetime(2018, 3, 11, 2, 30)  # noqa: DTZ001
    assert known_at_for("sec", "fundamental", moment=never) == utc(2018, 3, 11, 7, 30)


def test_a_filing_without_a_time_is_known_at_the_end_of_its_day() -> None:
    assert known_at_for("sec", "fundamental", day=date(2020, 1, 28)) == utc(2020, 1, 29, 4, 59, 59)


def test_a_moment_with_a_zone_is_only_converted() -> None:
    announced = datetime(2018, 5, 1, 9, 0, tzinfo=timezone(timedelta(hours=2)))
    assert known_at_for("synthetic", "events", moment=announced) == utc(2018, 5, 1, 7)


def test_which_rows_may_be_known_before_they_apply() -> None:
    policies = Policies.default()
    may = {pair for pair in policies.pairs() if policies.may_precede(*pair)}
    assert may == {pair for pair in policies.pairs() if pair[1] in {"events", "membership"}}
    assert {("synthetic", "events"), ("tiingo", "events"), ("synthetic", "membership")} <= may


@pytest.mark.parametrize(
    ("source", "group", "arguments"),
    [
        ("nobody", "price", {"day": date(2018, 1, 16)}),
        ("boc", "price", {"day": date(2018, 1, 16)}),
        ("tiingo", "price", {"day": date(2018, 1, 16), "exchange": "XLON"}),
        ("tiingo", "price", {"moment": utc(2018, 1, 16)}),  # the rule fixes the time
        ("synthetic", "events", {"day": date(2018, 1, 16)}),  # must be told when
        ("tiingo", "price", {}),
        ("sec", "fundamental", {"day": date(2018, 1, 16), "moment": utc(2018, 1, 16)}),
        ("tiingo", "price", {"day": utc(2018, 1, 16)}),  # a datetime is not a day
    ],
)
def test_questions_a_policy_cannot_answer(
    source: str, group: str, arguments: dict[str, object]
) -> None:
    with pytest.raises(PolicyError):
        known_at_for(source, group, **arguments)  # type: ignore[arg-type]


def test_asof_needs_a_time_zone() -> None:
    assert to_utc("2018-06-29T22:00:00Z") == utc(2018, 6, 29, 22)
    assert to_utc("2018-06-29T18:00:00-04:00") == utc(2018, 6, 29, 22)
    assert to_utc(utc(2018, 6, 29, 22)).tzinfo is UTC
    naive: list[str | datetime] = ["2018-06-29T22:00:00", "2018-06-29", datetime(2018, 6, 29)]  # noqa: DTZ001
    for bad in naive:
        with pytest.raises(NaiveTime):
            to_utc(bad)
    with pytest.raises(ValueError, match="yesterday"):
        to_utc("yesterday")


def test_the_day_is_the_one_in_new_york() -> None:
    assert new_york_day(utc(2018, 6, 30, 3, 59)) == date(2018, 6, 29)
    assert new_york_day(utc(2018, 6, 30, 4, 0)) == date(2018, 6, 30)
    assert new_york_day(utc(2018, 12, 31, 4, 59)) == date(2018, 12, 30)


GOOD = """
exchanges: {XNYS: America/New_York}
sources:
  tiingo:
    price: {zone: exchange, time: "17:00", may_precede: false}
"""


def test_another_file_can_be_used(tmp_path: Path) -> None:
    path = tmp_path / "policies.yaml"
    path.write_text(GOOD)
    policies = Policies.load(path)
    assert policies.known_at("tiingo", "price", day=date(2018, 1, 16)) == utc(2018, 1, 16, 22)


@pytest.mark.parametrize(
    ("old", "new"),
    [
        ('"17:00"', "17:00"),  # YAML reads this as the number 1020
        ('"17:00"', '"25:00"'),
        ("zone: exchange", "zone: America/Gotham"),
        ("may_precede: false", "may_precede: maybe"),
        ("may_precede: false", "may_preceed: false"),
        ("sources:", "source:"),
        ('time: "17:00", ', ""),  # neither a time nor a moment
        ("{XNYS: America/New_York}", "[XNYS]"),
    ],
)
def test_a_broken_file_is_refused(tmp_path: Path, old: str, new: str) -> None:
    path = tmp_path / "policies.yaml"
    assert old in GOOD
    path.write_text(GOOD.replace(old, new))
    with pytest.raises(PolicyError):
        Policies.load(path)


def test_every_settings_file_is_found_and_goes_into_the_wheel() -> None:
    build = tomllib.loads((ROOT / "pyproject.toml").read_text())["tool"]["hatch"]["build"]
    packaged = build["targets"]["wheel"]["force-include"]
    for name in ("policies.yaml", "universe_us_large.yaml"):
        assert config_file(name).read_text() == (ROOT / "configs" / name).read_text()
        assert packaged[f"configs/{name}"] == f"pitstore/{name}"
    with pytest.raises(FileNotFoundError, match=r"nothing\.yaml"):
        config_file("nothing.yaml")
