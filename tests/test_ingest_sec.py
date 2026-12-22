"""Company reports from the SEC, checked against recorded answers of three companies."""

import json
import re
from collections.abc import Callable
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import httpx
import pyarrow as pa
import pytest

from pitstore.ingest.http import FetchError, HttpClient, InvalidResponse
from pitstore.ingest.sec import PER_SECOND, MissingUserAgent, SecFundamentals
from pitstore.interfaces import Source
from pitstore.model import SCHEMA, SOURCE_SCHEMA, validate
from pitstore.testing import MemoryView

RECORDINGS = Path(__file__).parent / "fixtures" / "sec"
APPLE, SHOPIFY, ROYAL_BANK = "0000320193", "0001594805", "0001000275"
COMPANIES = {"AAPL": APPLE, "SHOP": SHOPIFY, "RY": ROYAL_BANK}
NEW_YORK = ZoneInfo("America/New_York")
Row = dict[str, Any]


class Sec:
    """Answers like the SEC, from files or from documents made up in a test."""

    def __init__(self, documents: dict[str, bytes] | None = None) -> None:
        self.documents = documents
        self.paths: list[str] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        path = f"{request.url.host}{request.url.path}"
        self.paths.append(path)
        facts = re.fullmatch(r"data\.sec\.gov/api/xbrl/companyfacts/(CIK\d{10}\.json)", path)
        header = re.fullmatch(
            r"www\.sec\.gov/Archives/edgar/data/[1-9]\d*/(\d{18})/([\d-]{20}\.hdr\.sgml)", path
        )
        if facts:
            name = f"companyfacts/{facts[1]}"
        elif header and header[2].replace("-", "").startswith(header[1]):
            name = f"headers/{header[2]}"
        else:
            return httpx.Response(400)
        if self.documents is not None:
            body = self.documents.get(name)
        else:
            file = RECORDINGS / name
            body = file.read_bytes() if file.exists() else None
        return httpx.Response(404) if body is None else httpx.Response(200, content=body)


def source(sec: Callable[[httpx.Request], httpx.Response], **companies: str) -> SecFundamentals:
    http = HttpClient(
        per_second=1000, transport=httpx.MockTransport(sec), sleep=lambda seconds: None
    )
    return SecFundamentals(companies, http=http)


def rows(sec: SecFundamentals) -> list[Row]:
    return pa.Table.from_batches(sec.fetch(), SOURCE_SCHEMA).to_pylist()


@pytest.fixture(scope="module")
def recorded() -> list[Row]:
    return rows(source(Sec(), **COMPANIES))


def pick(table: list[Row], entity: str, field: str, first: date | None = None) -> list[Row]:
    return [
        row
        for row in table
        if (row["entity_id"], row["field"]) == (entity, field)
        and first in (None, row["valid_from"])
    ]


# Made-up companies, for what the recordings don't have.


def fact(end: str, value: float, accession: str, filed: str, start: str | None = None) -> Row:
    entry = {"end": end, "val": value, "accn": accession, "form": "10-Q", "filed": filed}
    return entry if start is None else {"start": start, **entry}


def header(accession: str, accepted: str) -> bytes:
    lines = [f"<SEC-HEADER>{accession}.hdr.sgml : 20200101"]
    lines += [f"<ACCEPTANCE-DATETIME>{accepted}", f"<ACCESSION-NUMBER>{accession}", "</SEC-HEADER>"]
    return "\n".join(lines).encode()


def made_up(accepted: dict[str, str], **concepts: list[Row]) -> Sec:
    taxonomies: dict[str, Any] = {}
    for concept, entries in concepts.items():
        shares = "Shares" in concept
        taxonomy = "dei" if concept.startswith("Entity") else "us-gaap"
        units = {"shares" if shares else "USD": entries}
        taxonomies.setdefault(taxonomy, {})[concept] = {"units": units}
    document = {"cik": 1, "entityName": "Made up", "facts": taxonomies}
    documents = {"companyfacts/CIK0000000001.json": json.dumps(document).encode()}
    for accession, time in accepted.items():
        documents[f"headers/{accession}.hdr.sgml"] = header(accession, time)
    return Sec(documents)


A, B, C = "0000000001-20-000001", "0000000001-20-000002", "0000000001-20-000003"
CIK = "0000000001"


# The recordings


def test_every_row_follows_the_rules(recorded: list[Row]) -> None:
    validate(pa.Table.from_pylist(recorded, SOURCE_SCHEMA), schema=SOURCE_SCHEMA)
    assert {row["entity_id"] for row in recorded} == set(COMPANIES)


def test_apple_matches_values_worked_out_by_hand(recorded: list[Row]) -> None:
    # The 10-K for the year to 29 September 2018 was accepted on Monday 5 November at
    # 08:01:40 in New York, a day after the clocks went back: 13:01:40 UTC.
    accepted = datetime(2018, 11, 5, 13, 1, 40, tzinfo=UTC)
    same = {"entity_id": "AAPL", "source": "sec", "known_at": accepted}
    assert pick(recorded, "AAPL", "book_equity", date(2018, 9, 29)) == [
        {**same, "field": "book_equity", "value": 107_147_000_000.0,
         "valid_from": date(2018, 9, 29), "valid_to": None}
    ]  # fmt: skip
    assert pick(recorded, "AAPL", "shares_outstanding", date(2018, 10, 26)) == [
        {**same, "field": "shares_outstanding", "value": 4_745_398_000.0,
         "valid_from": date(2018, 10, 26), "valid_to": None}
    ]  # fmt: skip
    # The quarter to 31 March 2018: accepted on 2 May at 16:32:12, which is 20:32:12 UTC.
    assert pick(recorded, "AAPL", "net_income_q", date(2017, 12, 31)) == [
        {**same, "field": "net_income_q", "value": 13_822_000_000.0,
         "known_at": datetime(2018, 5, 2, 20, 32, 12, tzinfo=UTC),
         "valid_from": date(2017, 12, 31), "valid_to": date(2018, 4, 1)}
    ]  # fmt: skip


def test_known_before_the_filing_date_when_accepted_in_the_evening(recorded: list[Row]) -> None:
    # Accepted on 30 October 2019 at 18:12:36, filed under the 31st.
    (row,) = pick(recorded, "AAPL", "shares_outstanding", date(2019, 10, 18))
    assert row["known_at"] == datetime(2019, 10, 30, 22, 12, 36, tzinfo=UTC)


def test_a_restated_figure_is_two_rows(recorded: list[Row]) -> None:
    # Shopify's 2022 loss, given in thousands in February 2023 and in millions a year later.
    found = pick(recorded, "SHOP", "net_income_fy", date(2022, 1, 1))
    assert [(row["value"], row["known_at"]) for row in found] == [
        (-3_460_418_000.0, datetime(2023, 2, 16, 12, 24, 7, tzinfo=UTC)),
        (-3_460_000_000.0, datetime(2024, 2, 13, 12, 8, 30, tzinfo=UTC)),
    ]
    table = pa.Table.from_pylist(
        [{**row, "ingest_id": "000001-sec-00000000"} for row in found], SCHEMA
    )
    for asof, value in ((2023, -3_460_418_000.0), (2025, -3_460_000_000.0)):
        view = MemoryView(table, datetime(asof, 6, 1, tzinfo=UTC))
        assert view.latest(["SHOP"], ["net_income_fy"])["value"].to_list() == [value]


def test_a_figure_repeated_later_is_not_a_new_row(recorded: list[Row]) -> None:
    # Apple's equity on 29 September 2018 is in four filings, always the same.
    assert len(pick(recorded, "AAPL", "book_equity", date(2018, 9, 29))) == 1


def test_a_year_to_date_figure_is_never_stored(recorded: list[Row]) -> None:
    for row in recorded:
        if row["field"] in {"net_income_q", "net_income_fy"}:
            days = (row["valid_to"] - row["valid_from"]).days
            assert days in (range(89, 99) if row["field"] == "net_income_q" else range(364, 372))
    values = {row["value"] for row in recorded if row["entity_id"] == "AAPL"}
    assert 33_887_000_000.0 not in values  # six months to March 2018
    assert 45_406_000_000.0 not in values  # nine months to June 2018


def test_shares_come_from_the_cover_page(recorded: list[Row]) -> None:
    # The 10-K of 2020 repeats the count of September 2019 in shares after the 4-for-1 split.
    found = pick(recorded, "AAPL", "shares_outstanding")
    assert date(2019, 9, 28) not in {row["valid_from"] for row in found}
    assert len(found) == 35


def test_other_currencies_are_left_out_and_counted() -> None:
    sec = source(Sec(), RY=ROYAL_BANK)
    assert {row["field"] for row in rows(sec)} == {"shares_outstanding"}
    assert sec.skipped == {"not in US dollars": 59 + 87}


# What the recordings don't have


@pytest.mark.parametrize(
    ("start", "end", "field"),
    [
        ("2019-01-01", "2019-03-31", "net_income_q"),
        ("2019-01-01", "2019-03-25", "net_income_q"),  # 12 weeks
        ("2019-01-01", "2019-04-22", "net_income_q"),  # 16 weeks
        ("2019-01-01", "2019-06-17", None),  # 24 weeks
        ("2019-01-01", "2019-06-30", None),
        ("2019-01-01", "2019-09-30", None),
        ("2019-01-01", "2019-12-31", "net_income_fy"),
        ("2019-01-01", "2019-12-30", "net_income_fy"),  # 52 weeks
        ("2019-01-01", "2020-01-06", "net_income_fy"),  # 53 weeks
        ("2019-01-01", "2019-01-31", None),
        ("2018-01-01", "2019-12-31", None),
    ],
)
def test_the_length_of_the_period_decides(start: str, end: str, field: str | None) -> None:
    sec = made_up({A: "20200302160000"}, NetIncomeLoss=[fact(end, 5, A, "2020-03-02", start)])
    assert [row["field"] for row in rows(source(sec, AAA=CIK))] == ([field] if field else [])


@pytest.mark.parametrize("filed", ["2020-01-15", "2020-07-15", "2020-11-01", "2020-03-08"])
def test_without_a_header_it_is_known_at_the_end_of_the_filing_date(filed: str) -> None:
    sec = made_up({}, StockholdersEquity=[fact("2019-12-31", 5, A, filed)])
    company = source(sec, AAA=CIK)
    (row,) = rows(company)
    day = date.fromisoformat(filed)
    local = row["known_at"].astimezone(NEW_YORK)
    assert (local.date(), local.hour, local.minute, local.second) == (day, 23, 59, 59)
    assert row["known_at"] > datetime(day.year, day.month, day.day, 16, tzinfo=NEW_YORK)
    assert company.without_acceptance == (A,)


def test_a_header_without_a_time_counts_as_none() -> None:
    sec = made_up({A: ""}, StockholdersEquity=[fact("2019-12-31", 5, A, "2020-01-15")])
    company = source(sec, AAA=CIK)
    assert rows(company)[0]["known_at"] == datetime(2020, 1, 16, 4, 59, 59, tzinfo=UTC)
    assert company.without_acceptance == (A,)


def test_trouble_with_a_header_is_not_a_missing_header() -> None:
    working = made_up({}, StockholdersEquity=[fact("2019-12-31", 5, A, "2020-01-15")])

    def busy(request: httpx.Request) -> httpx.Response:
        return httpx.Response(503) if "Archives" in request.url.path else working(request)

    with pytest.raises(FetchError, match="503"):
        rows(source(busy, AAA=CIK))


def test_a_value_that_goes_back_is_three_rows() -> None:
    accepted = {A: "20200110100000", B: "20200210100000", C: "20200310100000"}
    entries = [
        fact("2019-12-31", value, accession, "2020-01-10")
        for accession, value in ((C, 5), (A, 5), (B, 6))
    ]
    found = rows(source(made_up(accepted, StockholdersEquity=entries), AAA=CIK))
    assert [(row["value"], row["known_at"].month) for row in found] == [(5, 1), (6, 2), (5, 3)]


def test_two_values_in_one_filing_are_neither_right() -> None:
    entries = [fact("2019-12-31", value, A, "2020-01-10") for value in (5, 6)]
    company = source(made_up({A: "20200110100000"}, StockholdersEquity=entries), AAA=CIK)
    assert rows(company) == []
    assert company.skipped == {"two values in one filing": 2}


def test_two_filings_in_the_same_second_leave_one_row() -> None:
    entries = [fact("2019-12-31", 5, A, "2020-01-10"), fact("2019-12-31", 6, B, "2020-01-10")]
    accepted = {A: "20200110100000", B: "20200110100000"}
    found = rows(source(made_up(accepted, StockholdersEquity=entries), AAA=CIK))
    assert [row["value"] for row in found] == [6]


def test_a_day_after_the_filing_is_a_typing_error() -> None:
    entries = [fact("2109-12-31", 5, A, "2020-01-10"), fact("2020-01-10", 6, A, "2020-01-10")]
    company = source(made_up({A: "20200110100000"}, StockholdersEquity=entries), AAA=CIK)
    assert [row["value"] for row in rows(company)] == [6]
    assert company.skipped == {"dated after the filing": 1}


def test_income_filed_before_its_period_is_over_is_a_typing_error() -> None:
    entries = [
        fact("2019-12-31", 5, A, "2019-12-31", "2019-10-01"),
        fact("2019-09-30", 6, A, "2019-12-31", "2019-07-01"),
    ]
    company = source(made_up({A: "20191231100000"}, NetIncomeLoss=entries), AAA=CIK)
    table = pa.Table.from_batches(company.fetch(), SOURCE_SCHEMA)
    validate(table, schema=SOURCE_SCHEMA)
    assert table["value"].to_pylist() == [6]
    assert company.skipped == {"dated after the filing": 1}


def test_equity_with_minorities_only_fills_gaps() -> None:
    both = "StockholdersEquityIncludingPortionAttributableToNoncontrollingInterest"
    sec = made_up(
        {A: "20200110100000", B: "20200410100000"},
        StockholdersEquity=[fact("2019-12-31", 5, A, "2020-01-10")],
        **{
            both: [
                fact("2019-12-31", 7, A, "2020-01-10"),
                fact("2019-12-31", 7, B, "2020-04-10"),  # an opening balance, not a correction
                fact("2020-03-31", 8, B, "2020-04-10"),
            ]
        },
    )
    found = rows(source(sec, AAA=CIK))
    assert [(row["valid_from"], row["value"]) for row in found] == [
        (date(2019, 12, 31), 5),
        (date(2020, 3, 31), 8),
    ]


def test_equity_without_minorities_keeps_its_place_once_it_is_there() -> None:
    both = "StockholdersEquityIncludingPortionAttributableToNoncontrollingInterest"
    sec = made_up(
        {A: "20200110100000", B: "20200210100000", C: "20200310100000"},
        StockholdersEquity=[fact("2019-12-31", 5, B, "2020-02-10")],
        **{both: [fact("2019-12-31", value, a, "2020-01-10") for a, value in ((A, 5), (C, 7))]},
    )
    assert [row["value"] for row in rows(source(sec, AAA=CIK))] == [5]


def test_without_a_cover_page_count_only_the_newest_balance_is_used() -> None:
    sec = made_up(
        {A: "20200110100000", B: "20210110100000"},
        CommonStockSharesOutstanding=[
            fact("2019-12-31", 100, A, "2020-01-10"),
            fact("2019-12-31", 400, B, "2021-01-10"),  # the old count in new shares
            fact("2020-12-31", 410, B, "2021-01-10"),
        ],
    )
    found = rows(source(sec, AAA=CIK))
    assert [(row["valid_from"], row["value"]) for row in found] == [
        (date(2019, 12, 31), 100),
        (date(2020, 12, 31), 410),
    ]


# Requests


def test_downloads_once_and_keeps_what_was_sent() -> None:
    sec = Sec()
    company = source(sec, SHOP=SHOPIFY)
    assert sec.paths == []
    raw = company.raw()
    rows(company)
    assert len(sec.paths) == len(set(sec.paths)) == len(raw)
    assert raw == {name: (RECORDINGS / name).read_bytes() for name in raw}
    assert f"companyfacts/CIK{SHOPIFY}.json" in raw
    assert "headers/0001594805-23-000011.hdr.sgml" in raw


def test_an_unknown_company_stops_the_ingest() -> None:
    with pytest.raises(FetchError, match="CIK0000000002"):
        rows(source(Sec({}), AAA="0000000002"))


@pytest.mark.parametrize(
    ("facts", "head"),
    [
        (b"<html>", header(A, "20200110100000")),
        (b'{"cik": 1}', header(A, "20200110100000")),
        (b'{"cik": 2, "facts": {}}', header(A, "20200110100000")),
        (None, b"<html>slow down</html>"),
        (None, header(B, "20200110100000")),
        (None, header(A, "yesterday")),
        (None, header(A, "20201350100000")),
    ],
)
def test_an_answer_it_does_not_understand_is_refused(facts: bytes | None, head: bytes) -> None:
    sec = made_up({}, StockholdersEquity=[fact("2019-12-31", 5, A, "2020-01-10")])
    assert sec.documents is not None
    sec.documents[f"headers/{A}.hdr.sgml"] = head
    if facts is not None:
        sec.documents[f"companyfacts/CIK{CIK}.json"] = facts
    with pytest.raises(InvalidResponse, match=r"CIK0000000001|0000000001-20-000001"):
        rows(source(sec, AAA=CIK))


@pytest.mark.parametrize("cik", ["320193", "CIK0000320193", ""])
def test_company_numbers_have_ten_digits(cik: str) -> None:
    with pytest.raises(ValueError, match="AAPL"):
        SecFundamentals({"AAPL": cik}, http=HttpClient(per_second=5))


@pytest.mark.parametrize(
    "agent", [None, "", "  ", "no contact", "Jané jane@example.test", "a@b\nc"]
)
def test_refuses_to_start_without_a_usable_user_agent(
    monkeypatch: pytest.MonkeyPatch, agent: str | None
) -> None:
    monkeypatch.delenv("SEC_USER_AGENT", raising=False)
    if agent is not None:
        monkeypatch.setenv("SEC_USER_AGENT", agent)
    with pytest.raises(MissingUserAgent, match="SEC_USER_AGENT") as caught:
        SecFundamentals({"AAPL": APPLE})
    if agent and agent.strip():
        assert agent not in str(caught.value)


def test_sends_the_user_agent_and_never_shows_it(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    agent = "Jane Doe jane@example.test"
    monkeypatch.setenv("SEC_USER_AGENT", agent)
    sent = []

    def refuse(request: httpx.Request) -> httpx.Response:
        sent.append(request.headers["user-agent"])
        return httpx.Response(403)

    company = SecFundamentals({"AAPL": APPLE}, transport=httpx.MockTransport(refuse))
    with pytest.raises(FetchError) as caught:
        rows(company)
    assert sent == [agent]
    output = capsys.readouterr()
    for text in (str(caught.value), repr(company), output.out, output.err):
        assert "jane" not in text.lower()


def test_it_is_a_source() -> None:
    company: Source = source(Sec(), AAPL=APPLE)
    assert company.name == "sec"


def test_asks_at_most_five_times_a_second() -> None:
    sec = made_up(
        {A: "20200110100000"}, StockholdersEquity=[fact("2019-12-31", 5, A, "2020-01-10")]
    )
    clock = [0.0]
    http = HttpClient(
        per_second=PER_SECOND, transport=httpx.MockTransport(sec),
        sleep=lambda seconds: clock.append(clock[-1] + seconds), clock=lambda: clock[-1],
    )  # fmt: skip
    rows(SecFundamentals({"AAA": CIK}, http=http))
    assert len(sec.paths) == 2
    assert clock[-1] == pytest.approx(0.2)
