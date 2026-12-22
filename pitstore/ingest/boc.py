"""The Bank of Canada's daily USD/CAD rate, from its public Valet API. No key needed.

The bank publishes one average rate per business day at 16:30 Eastern, which is when a row
counts as known. The API doesn't say if a rate was changed later.
"""

import json
import math
from collections.abc import Iterator
from datetime import date, timedelta
from functools import cached_property
from typing import Any

import pyarrow as pa

from pitstore.ingest.http import HttpClient, InvalidResponse
from pitstore.model import SOURCE_SCHEMA
from pitstore.policies import known_at_for

SERIES = "FXUSDCAD"
URL = f"https://www.bankofcanada.ca/valet/observations/{SERIES}/json"
_DAY = timedelta(days=1)


class BankOfCanada:
    """Canadian dollars per US dollar from `start` to `end`, both included.

    Without a range it's everything the bank has, which begins in January 2017. The
    download happens once, when something first needs it.
    """

    name = "boc"

    def __init__(
        self,
        *,
        start: date | None = None,
        end: date | None = None,
        http: HttpClient | None = None,
    ) -> None:
        if start and end and end < start:
            raise ValueError(f"the range starts on {start}, after it ends on {end}")
        self._range = {
            name: day.isoformat() for name, day in (("start_date", start), ("end_date", end)) if day
        }
        self._http = http or HttpClient(per_second=1)

    def fetch(self) -> Iterator[pa.RecordBatch]:
        """One row for each day with a rate."""
        rows = [
            {
                "entity_id": "USDCAD",
                "field": "fx_usdcad",
                "value": rate,
                "valid_from": day,
                "valid_to": day + _DAY,
                "known_at": known_at_for(self.name, "fx", day=day),
                "source": self.name,
            }
            for day, rate in self._rates.items()
            if rate is not None
        ]
        yield pa.RecordBatch.from_pylist(rows, SOURCE_SCHEMA)

    def raw(self) -> dict[str, bytes]:
        return {f"{SERIES}.json": self._body}

    @property
    def days_without_rate(self) -> tuple[date, ...]:
        """Days that were skipped: those sent without a value, and weekdays that are missing
        between the first and the last day. Most are bank holidays."""
        if not self._rates:
            return ()
        first, last = min(self._rates), max(self._rates)
        days = (first + _DAY * n for n in range((last - first).days + 1))
        return tuple(
            day
            for day in days
            if self._rates.get(day) is None and (day in self._rates or day.weekday() < 5)
        )

    @cached_property
    def _body(self) -> bytes:
        return self._http.get(URL, self._range)

    @cached_property
    def _rates(self) -> dict[date, float | None]:
        """Every day the bank sent. None where it sent no value."""
        try:
            answer = json.loads(self._body)
        except ValueError:
            raise InvalidResponse("the Bank of Canada's answer isn't JSON") from None
        observations = answer.get("observations") if isinstance(answer, dict) else None
        if not isinstance(observations, list):
            raise InvalidResponse("the Bank of Canada's answer has no list of observations")
        rates: dict[date, float | None] = {}
        for observation in observations:
            day, rate = _read(observation)
            if day in rates:
                raise InvalidResponse(f"the Bank of Canada sent {day} twice")
            rates[day] = rate
        if observations and not any(SERIES in observation for observation in observations):
            raise InvalidResponse(f"none of the Bank of Canada's days mentions {SERIES}")
        return rates


def _read(observation: Any) -> tuple[date, float | None]:
    try:
        day = date.fromisoformat(observation["d"])
        text = observation.get(SERIES, {}).get("v")
    except (AttributeError, KeyError, TypeError, ValueError):
        raise InvalidResponse(f"not an observation: {observation!r}") from None
    if text is None or not str(text).strip():
        return day, None
    try:
        rate = float(text)
    except (TypeError, ValueError):
        rate = math.nan
    if not (math.isfinite(rate) and rate > 0):
        raise InvalidResponse(f"the Bank of Canada's rate for {day} is {text!r}")
    return day, rate
