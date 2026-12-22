"""Trading sessions, checked against the holiday lists the two exchanges published."""

from datetime import UTC, date, datetime, timedelta

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from pitstore.calendars import CalendarError, TradingCalendar, trading_calendar
from pitstore.errors import PitstoreError

NEW_YORK = trading_calendar("XNYS")
TORONTO = trading_calendar("XTSE")


def utc(year: int, month: int, day: int, hour: int, minute: int = 0) -> datetime:
    return datetime(year, month, day, hour, minute, tzinfo=UTC)


def test_a_holiday_only_one_of_them_has() -> None:
    # Canada Day 2018 was a Sunday, so Toronto closed on Monday 2 July.
    friday, monday = date(2018, 6, 29), date(2018, 7, 2)
    assert NEW_YORK.on_or_before(monday) == monday
    assert TORONTO.on_or_before(monday) == friday
    # Independence Day, a Wednesday, closed only New York.
    tuesday, wednesday, thursday = date(2018, 7, 3), date(2018, 7, 4), date(2018, 7, 5)
    assert NEW_YORK.on_or_before(wednesday) == tuesday
    assert TORONTO.on_or_before(wednesday) == wednesday
    # Four sessions that week in both, but not the same four.
    assert NEW_YORK.between(monday, thursday) == [monday, tuesday, thursday]
    assert TORONTO.between(monday, thursday) == [tuesday, wednesday, thursday]


def test_a_weekend() -> None:
    friday, monday = date(2018, 6, 8), date(2018, 6, 11)
    for calendar in (NEW_YORK, TORONTO):
        assert calendar.on_or_before(date(2018, 6, 9)) == friday
        assert calendar.on_or_before(date(2018, 6, 10)) == friday
        assert calendar.on_or_before(monday) == monday
        assert calendar.back(monday, 1) == friday
        assert calendar.between(date(2018, 6, 9), date(2018, 6, 10)) == []


def test_back_counts_sessions_and_not_days() -> None:
    # 5 July back to 28 June: 3, 2, 29 and 28. The 4th and the weekend don't count.
    assert NEW_YORK.back(date(2018, 7, 5), 0) == date(2018, 7, 5)
    assert NEW_YORK.back(date(2018, 7, 5), 4) == date(2018, 6, 28)
    # In Toronto it's the 2nd that doesn't count: 4, 3, 29 and 28.
    assert TORONTO.back(date(2018, 7, 5), 4) == date(2018, 6, 28)
    assert TORONTO.back(date(2018, 7, 5), 2) == date(2018, 7, 3)
    assert NEW_YORK.back(date(2018, 7, 5), 2) == date(2018, 7, 2)


def test_a_half_day_is_a_session_that_closes_early() -> None:
    # New York closes at 13:00 on the day after Thanksgiving. Toronto has a full day.
    day = date(2018, 11, 23)
    assert NEW_YORK.hours(day) == (utc(2018, 11, 23, 14, 30), utc(2018, 11, 23, 18))
    assert TORONTO.hours(day) == (utc(2018, 11, 23, 14, 30), utc(2018, 11, 23, 21))
    assert NEW_YORK.back(date(2018, 11, 26), 1) == day
    assert NEW_YORK.back(date(2018, 11, 26), 2) == date(2018, 11, 21)
    # Both close at 13:00 on Christmas Eve.
    for calendar in (NEW_YORK, TORONTO):
        assert calendar.hours(date(2018, 12, 24))[1] == utc(2018, 12, 24, 18)


@pytest.mark.parametrize("calendar", [NEW_YORK, TORONTO], ids=lambda calendar: calendar.exchange)
def test_hours_follow_both_clock_changes(calendar: TradingCalendar) -> None:
    # 09:30 to 16:00 local time, five hours behind UTC in winter and four in summer.
    winter, summer = (14, 21), (13, 20)
    for day, (opens, closes) in {
        date(2018, 3, 9): winter,  # the clocks changed on Sunday 11 March
        date(2018, 3, 12): summer,
        date(2018, 11, 2): summer,  # and back on Sunday 4 November
        date(2018, 11, 5): winter,
    }.items():
        at = (day.year, day.month, day.day)
        assert calendar.hours(day) == (utc(*at, opens, 30), utc(*at, closes))
        assert all(type(moment) is datetime for moment in calendar.hours(day))


def test_closures_nobody_planned() -> None:
    # After 11 September 2001 New York stayed shut for the week, Toronto for two days.
    monday, week_end = date(2001, 9, 10), date(2001, 9, 14)
    assert NEW_YORK.between(monday, week_end) == [monday]
    assert TORONTO.between(monday, week_end) == [monday, date(2001, 9, 13), week_end]


def test_covers_1990_to_2030() -> None:
    for calendar in (NEW_YORK, TORONTO):
        assert calendar.on_or_before(date(1990, 1, 2)) == date(1990, 1, 2)
        assert calendar.on_or_before(date(2030, 12, 31)) == date(2030, 12, 31)
        year = calendar.between(date(2030, 1, 1), date(2030, 12, 31))
        assert 249 <= len(year) <= 253


def test_outside_the_covered_years_is_an_error() -> None:
    for calendar in (NEW_YORK, TORONTO):
        inside = calendar.on_or_before(date(1991, 1, 2))
        for day in (calendar.first - timedelta(days=1), calendar.last + timedelta(days=1)):
            with pytest.raises(CalendarError, match="covers"):
                calendar.on_or_before(day)
            with pytest.raises(CalendarError, match="covers"):
                calendar.between(min(day, inside), max(day, inside))
        with pytest.raises(CalendarError, match="covers"):
            calendar.back(inside, 20_000)
        # New Year's Day has no session, and the one before it isn't known.
        with pytest.raises(CalendarError, match="covers"):
            calendar.on_or_before(calendar.first)


def test_mistakes_are_refused() -> None:
    with pytest.raises(CalendarError, match="XLON"):
        trading_calendar("XLON")
    saturday = date(2018, 6, 9)
    with pytest.raises(CalendarError, match="not a session"):
        NEW_YORK.back(saturday, 1)
    with pytest.raises(CalendarError, match="not a session"):
        NEW_YORK.hours(saturday)
    with pytest.raises(CalendarError, match="-1"):
        NEW_YORK.back(date(2018, 6, 8), -1)
    assert NEW_YORK.between(date(2018, 6, 8), date(2018, 6, 7)) == []
    assert issubclass(CalendarError, PitstoreError)
    assert issubclass(CalendarError, ValueError)


@settings(deadline=None)
@given(
    st.sampled_from([NEW_YORK, TORONTO]),
    st.dates(date(1991, 6, 1), date(2030, 12, 31)),
    st.integers(0, 300),
)
def test_back_and_between_agree(calendar: TradingCalendar, day: date, n: int) -> None:
    session = calendar.on_or_before(day)
    earlier = calendar.back(session, n)
    span = calendar.between(earlier, day)
    assert len(span) == n + 1
    assert (span[0], span[-1]) == (earlier, session)
