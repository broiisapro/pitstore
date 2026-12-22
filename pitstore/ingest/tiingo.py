"""Daily prices, splits and dividends of US stocks from Tiingo.

Only what was traded is read: `close`, `volume`, `splitFactor` and `divCash`. The adjusted
columns are worked out with splits and dividends up to today, so they contain the future.

Tiingo's licence doesn't allow sharing its data. Keep it out of any public repository.
"""

import json
import math
import os
import re
from collections.abc import Iterable, Iterator
from contextlib import suppress
from datetime import UTC, date, datetime, timedelta
from functools import cached_property
from pathlib import Path
from typing import Any

import httpx
import pyarrow as pa

from pitstore.errors import PitstoreError
from pitstore.ingest.http import FetchError, HttpClient, InvalidResponse
from pitstore.ingest.universe import Universe
from pitstore.model import SOURCE_SCHEMA
from pitstore.policies import known_at_for, new_york_day

URL = "https://api.tiingo.com/tiingo/daily/{ticker}/prices"
FIRST_DAY = date(1960, 1, 1)
"""Without a start Tiingo would send only the newest day."""

_DAY = timedelta(days=1)
_TICKER = re.compile(r"[A-Z0-9][A-Z0-9.\-]*")


class MissingKey(PitstoreError, ValueError):
    """There is no key for Tiingo."""


class LimitReached(FetchError):
    """Tiingo's plan allows no more requests for now."""


class TiingoPrices:
    """Prices, volumes, splits and dividends of `tickers` from `start` to `end`, both included.

    `end` can be yesterday at the latest, because today's prices may still be corrected.
    With a `universe`, its members are rows too.

    There is one request for each ticker. Every answer is kept in the folder `cache`, so
    that the same question carries on where the limit of the plan stopped it.
    """

    name = "tiingo"

    def __init__(
        self,
        tickers: Iterable[str],
        *,
        start: date | None = None,
        end: date | None = None,
        universe: Universe | None = None,
        cache: Path | None = None,
        per_second: float = 2,
        transport: httpx.BaseTransport | None = None,
        today: date | None = None,
    ) -> None:
        self._tickers = tuple(tickers)
        for ticker in self._tickers:
            if not _TICKER.fullmatch(ticker):
                raise ValueError(f"{ticker!r} is not a ticker in capitals")
        yesterday = (today or new_york_day(datetime.now(UTC))) - _DAY
        self._start, self._end = start or FIRST_DAY, end or yesterday
        self._end_is_yesterday = end is None  # so tomorrow it will be another day
        if self._end > yesterday:
            raise ValueError(
                f"prices of {self._end} may still change; the newest day to ask for is {yesterday}"
            )
        if self._end < self._start:
            raise ValueError(f"the range starts on {self._start}, after it ends on {self._end}")
        self._universe = universe
        self._folder = (cache or _default_cache()) / f"{self._start}_{self._end}"
        self._http = HttpClient(
            per_second=per_second,
            headers={"Authorization": f"Token {_key()}"},
            final={httpx.codes.TOO_MANY_REQUESTS},
            transport=transport,
        )

    def fetch(self) -> Iterator[pa.RecordBatch]:
        """One batch for each ticker, and one for the members of the universe."""
        for ticker, body in self._bodies.items():
            rows = [
                {"entity_id": ticker, "source": self.name, **row}
                for entry in self._read(ticker, body)
                for row in _rows(entry)
            ]
            yield pa.RecordBatch.from_pylist(rows, SOURCE_SCHEMA)
        if self._universe:
            yield self._universe.members(self.name)

    def raw(self) -> dict[str, bytes]:
        answers = {f"prices/{ticker}.json": body for ticker, body in self._bodies.items()}
        return answers | (self._universe.raw() if self._universe else {})

    @property
    def skipped(self) -> dict[str, int]:
        """How many days were left out, for each reason."""
        missing = sum(
            not day["close"]
            for ticker, body in self._bodies.items()
            for day in self._read(ticker, body)
        )
        return {"without a price": missing} if missing else {}

    @cached_property
    def _bodies(self) -> dict[str, bytes]:
        return {ticker: self._body(ticker, n) for n, ticker in enumerate(self._tickers)}

    def _body(self, ticker: str, done: int) -> bytes:
        kept = self._folder / f"{ticker}.json"
        # A file that can't be read was cut off or changed: ask again.
        with suppress(FileNotFoundError, InvalidResponse):
            body = kept.read_bytes()
            self._read(ticker, body)
            return body
        try:
            body = self._http.get(
                URL.format(ticker=ticker),
                {"startDate": self._start.isoformat(), "endDate": self._end.isoformat()},
            )
        except FetchError as error:
            if error.status == httpx.codes.TOO_MANY_REQUESTS:
                raise self._limit(done) from None
            raise
        if b"run over your" in body[:500]:  # said with status 200 as well
            raise self._limit(done)
        self._read(ticker, body)
        self._folder.mkdir(parents=True, exist_ok=True)
        unfinished = kept.with_suffix(".part")
        unfinished.write_bytes(body)
        unfinished.replace(kept)
        return body

    def _limit(self, done: int) -> LimitReached:
        again = "run the same command again in an hour, or tomorrow, and it carries on from there"
        if self._end_is_yesterday:
            again = (
                "run the same command again in an hour and it carries on from there; after midnight"
                f" in New York add --end {self._end}, or it starts from the beginning"
            )
        return LimitReached(
            f"Tiingo's request limit is reached with {done} of {len(self._tickers)} tickers done;"
            f" {again}"
        )

    def _read(self, ticker: str, body: bytes) -> list[dict[str, Any]]:
        """The days of an answer, checked."""
        try:
            answer = json.loads(body)
            if not isinstance(answer, list):
                raise TypeError("not a list of days")
            days = [_read_day(entry) for entry in answer]
        except (AttributeError, KeyError, TypeError, ValueError) as error:
            raise InvalidResponse(
                f"Tiingo's prices for {ticker} have an unknown shape"
                f" ({type(error).__name__}: {str(error)[:80]})"
            ) from error
        dates = {day["date"] for day in days}
        if len(dates) < len(days):
            raise InvalidResponse(f"Tiingo sent a day of {ticker} twice")
        if dates and max(dates) > self._end:
            raise InvalidResponse(f"Tiingo sent prices for {ticker} after {self._end}")
        return days


def _read_day(entry: Any) -> dict[str, Any]:
    close, volume = entry["close"], entry["volume"]
    day = {
        "date": date.fromisoformat(entry["date"][:10]),
        "close": None if close is None else _number(close),
        "volume": None if volume is None else _number(volume),
        "dividend": _number(entry["divCash"]),
        "split": _number(entry["splitFactor"]),
    }
    if day["split"] == 0:
        raise ValueError("a split into nothing")
    return day


def _number(value: Any) -> float:
    if isinstance(value, bool) or not isinstance(value, int | float):
        raise TypeError(f"{value!r} is not a number")
    if not math.isfinite(value) or value < 0:
        raise ValueError(f"{value!r} can't be right")
    return float(value)


def _rows(day: dict[str, Any]) -> Iterator[dict[str, Any]]:
    first = day["date"]
    if day["close"]:
        known_at = known_at_for("tiingo", "price", day=first)
        for field in ("close", "volume"):
            if day[field] is None:
                continue
            yield {
                "field": field,
                "value": day[field],
                "valid_from": first,
                "valid_to": first + _DAY,
                "known_at": known_at,
            }
    for field, nothing in (("split", 1.0), ("dividend", 0.0)):
        if day[field] != nothing:
            yield {
                "field": field,
                "value": day[field],
                "valid_from": first,
                "valid_to": None,
                "known_at": known_at_for("tiingo", "events", day=first),
            }


def _key() -> str:
    key = os.environ.get("TIINGO_API_KEY", "").strip()
    if not re.fullmatch(r"[A-Za-z0-9]+", key):
        raise MissingKey(
            "Tiingo needs a key: make a free account on its website and put the key in the"
            " environment variable TIINGO_API_KEY."
        )
    return key


def _default_cache() -> Path:
    base = os.environ.get("XDG_CACHE_HOME")
    return (Path(base) if base else Path.home() / ".cache") / "pitstore" / "tiingo"
