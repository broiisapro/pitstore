"""Shares outstanding, book equity and net income from reports to the SEC.

The figures come from the SEC's company facts, which say which filing each one is from but
only give the day it was filed. The moment comes from the header of that filing. The SEC's
list of submissions has a time too, but it's often wrong, and a time that's too early would
show the future.
"""

import json
import os
import re
from collections import Counter, defaultdict
from collections.abc import Iterable, Iterator, Mapping
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from functools import cached_property
from typing import Any

import httpx
import pyarrow as pa

from pitstore.errors import PitstoreError
from pitstore.ingest.http import FetchError, HttpClient, InvalidResponse
from pitstore.ingest.universe import Universe
from pitstore.model import SOURCE_SCHEMA
from pitstore.policies import known_at_for, new_york_day

FACTS_URL = "https://data.sec.gov/api/xbrl/companyfacts/CIK{cik}.json"
HEADER_URL = "https://www.sec.gov/Archives/edgar/data/{number}/{folder}/{accession}.hdr.sgml"
PER_SECOND = 5
"""Half of what the SEC allows."""

SHARES, EQUITY, INCOME = "shares_outstanding", "book_equity", "net_income"
CONCEPTS = {
    SHARES: (
        ("dei", "EntityCommonStockSharesOutstanding"),  # on the cover page
        ("us-gaap", "CommonStockSharesOutstanding"),
    ),
    EQUITY: (
        ("us-gaap", "StockholdersEquity"),
        ("us-gaap", "StockholdersEquityIncludingPortionAttributableToNoncontrollingInterest"),
        ("ifrs-full", "EquityAttributableToOwnersOfParent"),
    ),
    INCOME: (
        ("us-gaap", "NetIncomeLoss"),
        ("us-gaap", "ProfitLoss"),
        ("ifrs-full", "ProfitLossAttributableToOwnersOfParent"),
    ),
}
"""Where each figure is looked for. A later name only fills gaps the earlier ones leave."""

QUARTER_DAYS = range(80, 121)
"""12 to 16 weeks. The shortest half year has 24."""
YEAR_DAYS = range(350, 381)

_DAY = timedelta(days=1)
_ACCESSION = re.compile(r"\d{10}-\d{2}-\d{6}")
_TAG = re.compile(r"^<(ACCEPTANCE-DATETIME|ACCESSION-NUMBER)>(.*)$", re.MULTILINE)


class MissingUserAgent(PitstoreError, ValueError):
    """The SEC wants to know who is asking, and nobody said."""


@dataclass(frozen=True)
class _Fact:
    """One figure in one filing. `rank` is the place of its name in `CONCEPTS`."""

    field: str
    value: float
    valid_from: date
    valid_to: date | None
    accession: str
    filed: date
    rank: int

    @property
    def complete(self) -> date:
        """The first day it can be reported: the day of a balance, or the day after a period."""
        return self.valid_to or self.valid_from


class SecFundamentals:
    """Figures of `companies`, given as ticker and 10-digit SEC number (CIK).

    A figure becomes a row when a filing gives it first and again whenever a later filing
    gives another value. With a `universe`, its members are rows too. The downloads happen
    once, when something first needs them.
    """

    name = "sec"

    def __init__(
        self,
        companies: Mapping[str, str],
        *,
        universe: Universe | None = None,
        http: HttpClient | None = None,
        transport: httpx.BaseTransport | None = None,
    ) -> None:
        for ticker, cik in companies.items():
            if not re.fullmatch(r"\d{10}", cik):
                raise ValueError(f"the SEC number of {ticker} must have 10 digits, not {cik!r}")
        self._companies = dict(companies)
        self._universe = universe
        self._http = http or HttpClient(
            per_second=PER_SECOND, headers={"User-Agent": _user_agent()}, transport=transport
        )
        self._raw: dict[str, bytes] = {}
        self._skipped: Counter[str] = Counter()
        self._without_acceptance: set[str] = set()

    def fetch(self) -> Iterator[pa.RecordBatch]:
        """One batch for each company, and one for the members of the universe."""
        for rows in self._rows:
            yield pa.RecordBatch.from_pylist(rows, SOURCE_SCHEMA)
        if self._universe:
            yield self._universe.members(self.name)

    def raw(self) -> dict[str, bytes]:
        _ = self._rows
        return self._raw | (self._universe.raw() if self._universe else {})

    @property
    def skipped(self) -> dict[str, int]:
        """How many figures were left out, for each reason."""
        _ = self._rows
        return dict(self._skipped)

    @property
    def without_acceptance(self) -> tuple[str, ...]:
        """Filings whose header is missing or has no time. Their figures count as known at the
        end of the filing date, which can only be late."""
        _ = self._rows
        return tuple(sorted(self._without_acceptance))

    @cached_property
    def _rows(self) -> list[list[dict[str, Any]]]:
        # All the facts first: a wrong company number then shows before thousands of headers.
        self._raw.clear()
        self._skipped.clear()
        self._without_acceptance.clear()
        found = {ticker: self._facts(cik) for ticker, cik in self._companies.items()}
        return [
            [
                {"entity_id": ticker, "source": self.name, **row}
                for row in self._versions(facts, self._known_at(self._companies[ticker], facts))
            ]
            for ticker, facts in found.items()
        ]

    def _facts(self, cik: str) -> list[_Fact]:
        name = f"CIK{cik}"
        body = self._raw[f"companyfacts/{name}.json"] = self._http.get(FACTS_URL.format(cik=cik))
        try:
            document = json.loads(body)
            if int(document["cik"]) != int(cik):
                raise InvalidResponse(f"the SEC sent the facts of another company for {name}")
            return list(self._read(document["facts"]))
        except InvalidResponse:
            raise
        except (AttributeError, KeyError, TypeError, ValueError) as error:
            raise InvalidResponse(
                f"the SEC's facts for {name} have an unknown shape ({type(error).__name__})"
            ) from error

    def _read(self, taxonomies: Any) -> Iterator[_Fact]:
        counts: list[_Fact] = []
        for figure, concepts in CONCEPTS.items():
            wanted = "shares" if figure == SHARES else "USD"
            other = "not in US dollars" if wanted == "USD" else "not in shares"
            for rank, (taxonomy, concept) in enumerate(concepts):
                units = taxonomies.get(taxonomy, {}).get(concept, {}).get("units", {})
                for unit, entries in units.items():
                    if unit != wanted:
                        self._skipped[other] += len(entries)
                        continue
                    facts = (_read_entry(figure, rank, entry) for entry in entries)
                    if figure == SHARES:
                        counts.extend(fact for fact in facts if fact)
                    else:
                        yield from (fact for fact in facts if fact)
        yield from _newest_counts(counts)

    def _known_at(self, cik: str, facts: Iterable[_Fact]) -> dict[str, datetime]:
        filed: dict[str, date] = {}
        for fact in facts:
            filed[fact.accession] = max(fact.filed, filed.get(fact.accession, fact.filed))
        return {
            accession: self._acceptance(cik, accession)
            or known_at_for(self.name, "fundamental", day=day)
            for accession, day in sorted(filed.items())
        }

    def _acceptance(self, cik: str, accession: str) -> datetime | None:
        url = HEADER_URL.format(
            number=int(cik), folder=accession.replace("-", ""), accession=accession
        )
        try:
            body = self._http.get(url)
        except FetchError as error:
            if error.status != httpx.codes.NOT_FOUND:
                raise
            self._without_acceptance.add(accession)
            return None
        self._raw[f"headers/{accession}.hdr.sgml"] = body
        tags = dict(reversed(_TAG.findall(body.decode("latin-1").replace("\r", ""))))
        if tags.get("ACCESSION-NUMBER", "").strip() != accession:
            raise InvalidResponse(f"the SEC sent something else for the header of {accession}")
        text = tags.get("ACCEPTANCE-DATETIME", "").strip()
        if not text:
            self._without_acceptance.add(accession)
            return None
        try:
            if not re.fullmatch(r"\d{14}", text):
                raise ValueError(text)
            moment = datetime.fromisoformat(f"{text[:8]}T{text[8:]}")
        except ValueError:
            raise InvalidResponse(f"{accession} was accepted at {text!r}, not a time") from None
        return known_at_for(self.name, "fundamental", moment=moment)

    def _versions(
        self, facts: Iterable[_Fact], known_at: Mapping[str, datetime]
    ) -> Iterator[dict[str, Any]]:
        """The first value of each period and every change of it, in the order they came out."""
        periods: dict[tuple[str, date], dict[str, list[_Fact]]] = defaultdict(
            lambda: defaultdict(list)
        )
        for fact in facts:
            if fact.complete > new_york_day(known_at[fact.accession]):
                self._skipped["dated after the filing"] += 1
                continue
            periods[fact.field, fact.valid_from][fact.accession].append(fact)
        for _, filings in sorted(periods.items()):
            versions: dict[datetime, _Fact] = {}
            newest: tuple[float, date | None] | None = None
            rank = max(map(len, CONCEPTS.values()))
            for accession in sorted(filings, key=lambda each: (known_at[each], each)):
                said = self._only(filings[accession])
                if said is None or said.rank > rank:
                    continue
                rank = said.rank
                if (said.value, said.valid_to) != newest:
                    versions[known_at[accession]] = said
                    newest = (said.value, said.valid_to)
            for moment, version in versions.items():
                yield {
                    "field": version.field,
                    "value": version.value,
                    "valid_from": version.valid_from,
                    "valid_to": version.valid_to,
                    "known_at": moment,
                }

    def _only(self, facts: list[_Fact]) -> _Fact | None:
        """What one filing says about one period, or None if it says two things."""
        best = min(fact.rank for fact in facts)
        chosen = {(fact.value, fact.valid_to): fact for fact in facts if fact.rank == best}
        if len(chosen) > 1:
            self._skipped["two values in one filing"] += len(chosen)
            return None
        return next(iter(chosen.values()))


def _user_agent() -> str:
    agent = os.environ.get("SEC_USER_AGENT", "").strip()
    if "@" not in agent or not (agent.isascii() and agent.isprintable()):
        raise MissingUserAgent(
            "The SEC wants a name and an email address with every request: put them in the"
            " environment variable SEC_USER_AGENT, in plain letters and on one line."
        )
    return agent


def _read_entry(figure: str, rank: int, entry: Mapping[str, Any]) -> _Fact | None:
    """None if the period is neither a quarter nor a year."""
    end = date.fromisoformat(entry["end"])
    field, first, valid_to = figure, end, None
    if figure == INCOME:
        first = date.fromisoformat(entry["start"])
        days = (end - first).days + 1
        if days in QUARTER_DAYS:
            field = "net_income_q"
        elif days in YEAR_DAYS:
            field = "net_income_fy"
        else:
            return None
        valid_to = end + _DAY
    accession = entry["accn"]
    if not _ACCESSION.fullmatch(accession):
        raise ValueError(accession)
    filed = date.fromisoformat(entry["filed"])
    return _Fact(field, float(entry["val"]), first, valid_to, accession, filed, rank)


def _newest_counts(facts: Iterable[_Fact]) -> Iterator[_Fact]:
    """The newest share count of each filing, from the cover page if it has one.

    After a split a report repeats old counts in new shares. Those aren't corrections: the
    split itself is stored too, and would be applied twice.
    """
    filings: dict[str, list[_Fact]] = defaultdict(list)
    for fact in facts:
        filings[fact.accession].append(fact)
    for counts in filings.values():
        best = min(fact.rank for fact in counts)
        newest = max(fact.valid_from for fact in counts if fact.rank == best)
        yield from (f for f in counts if (f.rank, f.valid_from) == (best, newest))
