"""Seeded made-up market data with the traps that catch careless research.

`generate` gives the rows and `events` lists every trap in words and numbers, so that a
person can work out the right answer to a question without running any query.

Everything is computed with whole numbers: prices in cents, returns picked from a table by
random integers from a generator written here. No floating-point sum and no library's
random numbers are involved, so the rows are the same on every machine.
"""

from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta
from typing import Any

import exchange_calendars
import numpy as np
import numpy.typing as npt
import pyarrow as pa

from pitstore.model import SOURCE_SCHEMA
from pitstore.policies import known_at_for

LAST_DAY = date(2019, 12, 31)
"""The data always ends here, whatever its length."""

UNIVERSE = "synth_all"
KINDS = (
    "restatement",
    "split_known_early",
    "split_known_late",
    "split_and_dividend",
    "delisting",
    "withdrawal",
    "missing_price",
    "shares_before_split",
)
"""The traps. Each comes once in every 20 entities."""

_BLOCK = 20
_SPLITS = {"split_known_early", "split_known_late", "split_and_dividend", "shares_before_split"}
_NOTICE = {"split_known_early": 40, "split_known_late": 3}  # sessions, otherwise 15
_LOWEST_PRICE = 100  # cents

# Daily returns in hundredths of a percent. They add up to 126, so a price
# rises by 0.035% on a usual day.
_FALLS = [480, 310, 235, 190, 158, 132, 112, 96, 82, 69, 57, 46, 36, 27, 18, 10, 2]
_RISES = [5, 11, 17, 24, 32, 41, 50, 60, 70, 81, 93, 107, 123, 142, 166, 196, 243, 320, 405]
_RETURNS = np.array([-change for change in _FALLS] + _RISES, dtype=np.int64)

# Each use of random numbers has a stream of its own, so adding one leaves the rest alone.
_ROLE, _START, _RETURN, _VOLUME, _TURNOVER, _PAYS, _YIELD, _WHEN, _RATIO, _DELAY = range(10)
_MINUTE, _INCOME, _SHARES, _FIRST_SHARES, _EQUITY, _RATE, _CHANGE, _LATER = range(10, 18)

_MASK = 2**64 - 1
_STEP = 0x9E3779B97F4A7C15

Numbers = npt.NDArray[Any]


@dataclass(frozen=True)
class Event:
    """One trap: what happened to whom, and the numbers needed to answer questions about it."""

    kind: str
    entity_id: str
    text: str
    facts: Mapping[str, Any]


def generate(seed: int, entities: int, years: int) -> pa.Table:
    """Rows in `SOURCE_SCHEMA` for `SYN000001` onwards, ending on 31 December 2019.

    From 20 entities up, every kind of trap is there. The first entities stay the same when
    more are added.
    """
    return _Market(seed, entities, years).rows()


def events(seed: int, entities: int, years: int) -> list[Event]:
    """Every trap in the rows that `generate` gives for the same arguments."""
    return _Market(seed, entities, years).events


def _mix(x: Any) -> Any:
    """The finishing step of SplitMix64, for a whole number or an array of uint64."""
    x = (x ^ (x >> 30)) * 0xBF58476D1CE4E5B9 & _MASK
    x = (x ^ (x >> 27)) * 0x94D049BB133111EB & _MASK
    return x ^ (x >> 31)


def _draw(seed: int, stream: int, a: Any, b: Any = 0) -> Any:
    """64 random bits that depend only on the arguments, so nothing depends on call order."""
    x = _mix((seed * _STEP + stream) & _MASK)
    x = _mix((a * _STEP + x) & _MASK)
    return _mix((b * _STEP + x) & _MASK)


def _name(number: int) -> str:
    return f"SYN{number:06d}"


def _weekday(day: date) -> date:
    """The day itself, or the Monday after a weekend."""
    return day + timedelta(days=(0, 0, 0, 0, 0, 2, 1)[day.weekday()])


def _moment(group: str, day: date, clock: time) -> datetime:
    """A clock time in New York, as UTC."""
    return known_at_for("synthetic", group, moment=datetime.combine(day, clock))


@dataclass
class _Action:
    """A split, a dividend or both. Positions count sessions from the first."""

    number: int
    announced: int
    ex: int
    ratio: int = 1
    yield_bp: int = 0
    dividend: int = 0  # cents, filled in once the price is known


@dataclass
class _Rows:
    """Rows collected one at a time, for everything but prices."""

    columns: dict[str, list[Any]] = field(
        default_factory=lambda: {name: [] for name in SOURCE_SCHEMA.names}
    )

    def add(
        self,
        entity: str,
        name: str,
        value: float | None,
        valid_from: date,
        valid_to: date | None,
        known_at: datetime,
    ) -> None:
        row = (entity, name, value, valid_from, valid_to, known_at, "synthetic")
        for column, item in zip(self.columns.values(), row, strict=True):
            column.append(item)

    def table(self) -> pa.Table:
        return pa.table(self.columns, schema=SOURCE_SCHEMA)


class _Market:
    def __init__(self, seed: int, entities: int, years: int) -> None:
        if not 1 <= entities <= 999_999:
            raise ValueError(f"entities must be from 1 to 999999, not {entities}")
        if not 2 <= years <= 50:
            raise ValueError(f"years must be from 2 to 50, not {years}")
        self.seed = seed
        self.numbers = range(1, entities + 1)
        self.first_year = LAST_DAY.year + 1 - years
        first = date(self.first_year, 1, 1)
        calendar = exchange_calendars.get_calendar(
            "XNYS", start=first - timedelta(days=30), end=LAST_DAY + timedelta(days=30)
        )
        self.sessions: list[date] = [
            stamp.date() for stamp in calendar.sessions_in_range(str(first), str(LAST_DAY))
        ]
        self._days = np.array([_day_number(day) for day in self.sessions], dtype=np.int64)
        self.price_known = [known_at_for("synthetic", "price", day=day) for day in self.sessions]
        self.roles = self._roles()
        self.last = {
            number: self._middle(number, 2, 3) if role == "delisting" else len(self.sessions) - 1
            for number, role in self._each()
        }
        self.missing = {
            number: self._middle(number, 1, 3)
            for number, role in self._each()
            if role == "missing_price"
        }
        self.actions = self._actions()
        self.closes = self._prices()
        self.few = _Rows()
        self.events: list[Event] = []
        self._add_actions()
        for number, role in self._each():
            self._add_reports(number, role)
            self._add_membership(number, role)
        self._add_rates()
        for number, session in self.missing.items():
            day = self.sessions[session]
            self._event(
                "missing_price", number, f"has no close and no volume on {day}", session=day
            )
        self.events.sort(key=lambda event: (KINDS.index(event.kind), event.entity_id))

    def rows(self) -> pa.Table:
        return pa.concat_tables([self._price_rows(), self.few.table()])

    def _pick(self, stream: int, a: int, low: int, high: int, b: int = 0) -> int:
        """A whole number from `low` to `high`, both included."""
        return low + int(_draw(self.seed, stream, a, b)) % (high - low + 1)

    def _roles(self) -> dict[int, str]:
        """Which entity gets which trap: one of each in every block of 20."""
        roles: dict[int, str] = {}
        for start in range(1, len(self.numbers) + 1, _BLOCK):
            block = range(start, start + _BLOCK)
            order = sorted(block, key=lambda number: int(_draw(self.seed, _ROLE, number)))
            roles.update(zip(order, KINDS, strict=False))
        return {number: role for number, role in roles.items() if number in self.numbers}

    def _each(self) -> Iterable[tuple[int, str | None]]:
        return ((number, self.roles.get(number)) for number in self.numbers)

    def _middle(self, number: int, low: int, high: int) -> int:
        """A session between `low` and `high` quarters of the way through."""
        n = len(self.sessions)
        return self._pick(_WHEN, number, n * low // 4, n * high // 4)

    def _event(self, kind: str, number: int, text: str, **facts: Any) -> None:
        entity = _name(number)
        self.events.append(Event(kind, entity, f"{entity} {text}.", facts))

    # Prices, splits and dividends

    def _actions(self) -> list[_Action]:
        found = []
        for number, role in self._each():
            if role in _SPLITS:
                ex = self._middle(number, 1, 3)
                ratio = self._pick(_RATIO, number, 2, 4)
                action = _Action(number, ex - _NOTICE.get(role, 15), ex, ratio)
                if role == "split_and_dividend":
                    action.yield_bp = self._pick(_YIELD, number, 100, 200)
                found.append(action)
            elif self._pick(_PAYS, number, 0, 1):
                found += self._regular_dividends(number)
        return found

    def _regular_dividends(self, number: int) -> Iterable[_Action]:
        """Four a year, announced 15 sessions before the ex-date."""
        day_of_month = self._pick(_WHEN, number, 10, 20)
        for year in range(self.first_year, LAST_DAY.year + 1):
            for month in (2, 5, 8, 11):
                ex = int(np.searchsorted(self._days, _day_number(date(year, month, day_of_month))))
                if 15 <= ex <= self.last[number]:
                    size = self._pick(_YIELD, number, 20, 80, b=year * 12 + month)
                    yield _Action(number, ex - 15, ex, yield_bp=size)

    def _prices(self) -> Numbers:
        """Raw closes in cents, one row per session and one column per entity."""
        numbers = np.array(self.numbers, dtype=np.uint64)
        days = self._days.astype(np.uint64)[:, None]
        picked = _draw(self.seed, _RETURN, numbers[None, :], days) % len(_RETURNS)
        returns = _RETURNS[picked.astype(np.int64)]
        price = 2_000 + (_draw(self.seed, _START, numbers) % 18_000).astype(np.int64)
        for number, role in self._each():
            if role in _SPLITS:
                price[number - 1] += 20_000
        by_session: dict[int, list[_Action]] = {}
        for action in self.actions:
            by_session.setdefault(action.ex, []).append(action)
        closes = np.empty(returns.shape, dtype=np.int64)
        for session, change in enumerate(returns):
            for action in by_session.get(session, ()):
                column = action.number - 1
                price[column] //= action.ratio
                if action.yield_bp:
                    # The size is set when it's announced, in shares as they are on the ex-date.
                    then = int(closes[action.announced, column]) // action.ratio
                    action.dividend = max(1, then * action.yield_bp // 10_000)
                    price[column] -= action.dividend
            price = np.maximum(price + (price * change + 5_000) // 10_000, _LOWEST_PRICE)
            closes[session] = price
        return closes

    def _price_rows(self) -> pa.Table:
        """Close and volume of every entity on every session it traded."""
        traded = np.ones(self.closes.T.shape, dtype=bool)
        for number, last in self.last.items():
            traded[number - 1, last + 1 :] = False
        for number, session in self.missing.items():
            traded[number - 1, session] = False
        which, when = np.nonzero(traded)
        session = pa.array(when)
        entity = pa.array([_name(number) for number in self.numbers], pa.string())
        next_day = [day + timedelta(days=1) for day in self.sessions]
        shared = {
            "entity_id": entity.take(pa.array(which)),
            "valid_from": pa.array(self.sessions, pa.date32()).take(session),
            "valid_to": pa.array(next_day, pa.date32()).take(session),
            "known_at": pa.array(self.price_known, SOURCE_SCHEMA.field("known_at").type).take(
                session
            ),
            "source": pa.repeat("synthetic", len(which)),
        }
        parts = {
            "close": self.closes.T[traded] / 100,
            "volume": self._volumes().T[traded].astype(np.float64),
        }
        return pa.concat_tables(
            pa.table(
                shared | {"field": pa.repeat(name, len(which)), "value": pa.array(values)}
            ).select(SOURCE_SCHEMA.names)
            for name, values in parts.items()
        )

    def _volumes(self) -> Numbers:
        """Shares traded: 50% to 150% of a usual day, and more of them after a split."""
        numbers = np.array(self.numbers, dtype=np.uint64)
        days = self._days.astype(np.uint64)[:, None]
        usual = 100_000 + (_draw(self.seed, _VOLUME, numbers) % 5_000_000).astype(np.int64)
        percent = 50 + (_draw(self.seed, _TURNOVER, numbers[None, :], days) % 101).astype(np.int64)
        volumes: Numbers = usual * percent // 100
        for action in self.actions:
            volumes[action.ex :, action.number - 1] *= action.ratio
        return volumes

    def _add_actions(self) -> None:
        for action in self.actions:
            entity = _name(action.number)
            ex_date = self.sessions[action.ex]
            known_at = _moment("events", self.sessions[action.announced], time(8, 30))
            if action.ratio > 1:
                self.few.add(entity, "split", action.ratio, ex_date, None, known_at)
            if action.dividend:
                self.few.add(entity, "dividend", action.dividend / 100, ex_date, None, known_at)
            role = self.roles.get(action.number)
            if role not in _SPLITS or role == "shares_before_split":
                continue
            before = self.sessions[action.ex - 1]
            closes = [
                int(self.closes[action.ex + step, action.number - 1]) / 100 for step in (-1, 0)
            ]
            facts = {
                "ratio": action.ratio,
                "ex_date": ex_date,
                "known_at": known_at,
                "session_before": before,
                "close_before": closes[0],
                "close_on_ex_date": closes[1],
            }
            text = (
                f"splits {action.ratio}-for-1 with ex-date {ex_date}, known at {known_at}; "
                f"raw close {closes[0]:.2f} on {before} and {closes[1]:.2f} on the ex-date"
            )
            if role == "split_and_dividend":
                facts["dividend"] = action.dividend / 100
                text += f"; a dividend of {action.dividend / 100:.2f} per new share the same day"
            if role == "split_known_late":
                facts["asof"] = _moment("events", self.sessions[action.ex - 10], time(20))
                text += f"; nobody knew at {facts['asof']}"
            self._event(role, action.number, text, **facts)

    # Company reports

    def _add_reports(self, number: int, role: str | None) -> None:
        """Quarterly balances and income, filed 25 to 74 days after the quarter ends."""
        entity = _name(number)
        split = next((a for a in self.actions if a.number == number and a.ratio > 1), None)
        last_day = self.sessions[self.last[number]]
        shares = self._pick(_FIRST_SHARES, number, 20_000_000, 400_000_000)
        equity = shares * self._pick(_EQUITY, number, 5, 40)
        income_of_year = 0
        counts: list[tuple[date, int, datetime]] = []
        balances: list[tuple[date, int, datetime]] = []
        incomes: list[tuple[date, int, datetime]] = []
        start = date(self.first_year - 1, 1, 1)
        divided = False
        while start < LAST_DAY:
            quarter = start.year * 4 + start.month // 3
            end = _next_quarter(start)
            balance_day = end - timedelta(days=1)
            if split and not divided and self.sessions[split.ex] <= balance_day:
                shares *= split.ratio
                divided = True
            shares += shares * self._pick(_SHARES, number, -30, 30, b=quarter) // 10_000
            income = equity * self._pick(_INCOME, number, -100, 400, b=quarter) // 10_000
            equity += income
            income_of_year = income + (income_of_year if start.month > 1 else 0)
            full_year = start.month == 10
            delay = self._pick(_DELAY, number, 45, 72) if full_year else 0
            delay = delay or self._pick(_DELAY, number, 25, 42, b=quarter)
            filed = self._evening(number, _weekday(balance_day + timedelta(days=delay)), quarter)
            if filed.date() > last_day:
                break
            self.few.add(entity, "shares_outstanding", shares, balance_day, None, filed)
            self.few.add(entity, "book_equity", equity, balance_day, None, filed)
            self.few.add(entity, "net_income_q", income, start, end, filed)
            counts.append((balance_day, shares, filed))
            balances.append((balance_day, equity, filed))
            if full_year:
                first = date(start.year, 1, 1)
                self.few.add(entity, "net_income_fy", income_of_year, first, end, filed)
                incomes.append((first, income_of_year, filed))
            start = end
        if role == "restatement":
            self._restate(number, incomes)
        elif role == "withdrawal":
            self._withdraw(number, balances)
        elif role == "shares_before_split" and split:
            self._count_before_split(number, split, counts)

    def _evening(self, number: int, day: date, salt: int) -> datetime:
        minutes = 16 * 60 + self._pick(_MINUTE, number, 5, 95, b=salt)
        return _moment("fundamental", day, time(minutes // 60, minutes % 60))

    def _restate(self, number: int, incomes: list[tuple[date, int, datetime]]) -> None:
        """Lower a year's income while it's still the newest year."""
        year, value, filed = incomes[self._pick(_LATER, number, 0, len(incomes) - 1)]
        later = _weekday(filed.date() + timedelta(days=self._pick(_LATER, number, 120, 200, b=1)))
        known_at = self._evening(number, later, 1)
        lower = value - 1_000 - abs(value) * self._pick(_CHANGE, number, 5, 30) // 100
        end = date(year.year + 1, 1, 1)
        self.few.add(_name(number), "net_income_fy", lower, year, end, known_at)
        self._event(
            "restatement",
            number,
            f"reports a net income of {value} for {year.year} at {filed} and restates it to "
            f"{lower} at {known_at}",
            field="net_income_fy",
            valid_from=year,
            first_value=value,
            first_known_at=filed,
            new_value=lower,
            new_known_at=known_at,
        )

    def _withdraw(self, number: int, balances: list[tuple[date, int, datetime]]) -> None:
        """Take back a book equity before the next one is filed."""
        day, value, filed = balances[self._pick(_LATER, number, 2, len(balances) - 2)]
        later = _weekday(filed.date() + timedelta(days=self._pick(_LATER, number, 7, 14, b=1)))
        known_at = self._evening(number, later, 1)
        self.few.add(_name(number), "book_equity", None, day, None, known_at)
        self._event(
            "withdrawal",
            number,
            f"reports a book equity of {value} for {day} at {filed} and withdraws it at "
            f"{known_at}; until the next report there is no value",
            field="book_equity",
            valid_from=day,
            first_value=value,
            first_known_at=filed,
            withdrawn_at=known_at,
        )

    def _count_before_split(
        self, number: int, split: _Action, counts: list[tuple[date, int, datetime]]
    ) -> None:
        session = split.ex + 2
        asof = _moment("events", self.sessions[session], time(20))
        day, shares, _ = max(count for count in counts if count[2] <= asof)
        close = int(self.closes[session, number - 1]) / 100
        ex_date = self.sessions[split.ex]
        self._event(
            "shares_before_split",
            number,
            f"splits {split.ratio}-for-1 on {ex_date}, but at {asof} the newest share count is "
            f"{shares} for {day}, from before the split; the close is {close:.2f}",
            ratio=split.ratio,
            ex_date=ex_date,
            asof=asof,
            shares_date=day,
            shares=shares,
            session=self.sessions[session],
            close=close,
        )

    # Universe and exchange rate

    def _add_membership(self, number: int, role: str | None) -> None:
        entity, joined = _name(number), self.sessions[0]
        known_at = _moment("membership", joined - timedelta(days=1), time(17))
        self.few.add(entity, UNIVERSE, 1, joined, None, known_at)
        if role != "delisting":
            return
        last = self.last[number]
        left = self.sessions[last] + timedelta(days=1)
        known_at = _moment("membership", self.sessions[last - 10], time(17))
        self.few.add(entity, UNIVERSE, 1, joined, left, known_at)
        self._event(
            "delisting",
            number,
            f"trades for the last time on {self.sessions[last]} and is out of {UNIVERSE} from "
            f"{left}, known at {known_at}",
            last_session=self.sessions[last],
            left_on=left,
            known_at=known_at,
        )

    def _add_rates(self) -> None:
        """Canadian dollars per US dollar, in steps of 0.0001."""
        rate = 12_500
        for day in self.sessions:
            step = self._pick(_RATE, 0, -60, 60, b=_day_number(day))
            rate = min(max(rate + step, 9_500), 16_000)
            known_at = known_at_for("synthetic", "fx", day=day)
            tomorrow = day + timedelta(days=1)
            self.few.add("USDCAD", "fx_usdcad", rate / 10_000, day, tomorrow, known_at)


def _day_number(day: date) -> int:
    return day.toordinal()


def _next_quarter(start: date) -> date:
    return date(start.year + start.month // 10, (start.month + 2) % 12 + 1, 1)
