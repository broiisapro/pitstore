"""Trading sessions of the two exchanges, so that nothing counts days or rows by mistake."""

from bisect import bisect_left, bisect_right
from datetime import UTC, date, datetime
from functools import cache

import exchange_calendars

from pitstore.errors import PitstoreError

# New York's closures are known far back; Toronto's aren't used before 1990. Years to come
# follow today's holiday rules, so a closure nobody has announced yet is missing from them.
_COVERED = {
    "XNYS": (date(1960, 1, 1), date(2035, 12, 31)),
    "XTSE": (date(1990, 1, 1), date(2035, 12, 31)),
}


class CalendarError(PitstoreError, ValueError):
    """A day, exchange or number of sessions the calendars can't answer for."""


class TradingCalendar:
    """The sessions of one exchange from `first` to `last`. Any other day is an error."""

    def __init__(self, exchange: str) -> None:
        if exchange not in _COVERED:
            raise CalendarError(f"no calendar for {exchange!r}, only {', '.join(_COVERED)}")
        self.exchange = exchange
        self.first, self.last = _COVERED[exchange]
        schedule = exchange_calendars.get_calendar(
            exchange, start=self.first.isoformat(), end=self.last.isoformat()
        ).schedule
        self._sessions: list[date] = [stamp.date() for stamp in schedule.index]
        self._opens = schedule["open"]
        self._closes = schedule["close"]

    def on_or_before(self, day: date) -> date:
        """The day itself if it's a session, otherwise the last one before it."""
        self._require_covered(day)
        position = bisect_right(self._sessions, day) - 1
        if position < 0:
            raise self._not_covered(f"the session before {day}")
        return self._sessions[position]

    def back(self, session: date, n: int) -> date:
        """The session `n` sessions before this one."""
        if n < 0:
            raise CalendarError(f"the number of sessions to go back can't be {n}")
        position = self._position(session) - n
        if position < 0:
            raise self._not_covered(f"{n} sessions before {session}")
        return self._sessions[position]

    def between(self, start: date, end: date) -> list[date]:
        """The sessions from `start` to `end`, both included."""
        self._require_covered(start)
        self._require_covered(end)
        return self._sessions[
            bisect_left(self._sessions, start) : bisect_right(self._sessions, end)
        ]

    def hours(self, session: date) -> tuple[datetime, datetime]:
        """When a session opens and closes, in UTC. A half day closes early."""
        position = self._position(session)
        opens, closes = self._opens.iloc[position], self._closes.iloc[position]
        return opens.to_pydatetime().astimezone(UTC), closes.to_pydatetime().astimezone(UTC)

    def _position(self, session: date) -> int:
        self._require_covered(session)
        position = bisect_left(self._sessions, session)
        if position == len(self._sessions) or self._sessions[position] != session:
            raise CalendarError(f"{session} is not a session of {self.exchange}")
        return position

    def _require_covered(self, day: date) -> None:
        if not self.first <= day <= self.last:
            raise self._not_covered(str(day))

    def _not_covered(self, what: str) -> CalendarError:
        return CalendarError(
            f"{what} is unknown: the calendar of {self.exchange} covers {self.first} to {self.last}"
        )


@cache
def trading_calendar(exchange: str = "XNYS") -> TradingCalendar:
    """The calendar of `XNYS` (New York) or `XTSE` (Toronto), made once."""
    return TradingCalendar(exchange)
