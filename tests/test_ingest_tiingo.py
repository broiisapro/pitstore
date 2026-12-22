"""Prices from Tiingo, on invented numbers in the shape it documents."""

import json
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import pyarrow as pa
import pytest

from pitstore.ingest.http import FetchError, HttpClient, InvalidResponse
from pitstore.ingest.tiingo import LimitReached, MissingKey, TiingoPrices
from pitstore.interfaces import Source
from pitstore.model import SOURCE_SCHEMA, validate

MADE_UP = (Path(__file__).parent / "fixtures" / "tiingo" / "made_up.json").read_bytes()
KEY = "madeup"
START, END = date(2024, 3, 6), date(2024, 3, 11)
Row = dict[str, Any]


class Tiingo:
    """Answers `allowed` requests and then refuses, like the free plan."""

    def __init__(self, body: bytes = MADE_UP, allowed: int = 1000) -> None:
        self.body = body
        self.allowed = allowed
        self.refusal = httpx.Response(429)
        self.requests: list[httpx.Request] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if self.allowed == 0:
            return self.refusal
        self.allowed -= 1
        return httpx.Response(200, content=self.body)

    @property
    def tickers(self) -> list[str]:
        return [request.url.path.split("/")[3] for request in self.requests]


@pytest.fixture(autouse=True)
def key(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("TIINGO_API_KEY", KEY)


def source(tiingo: Tiingo, cache: Path, *tickers: str, **options: Any) -> TiingoPrices:
    options = {"start": START, "end": END, "per_second": 1000, **options}
    transport = httpx.MockTransport(tiingo)
    return TiingoPrices(tickers or ("AAA",), cache=cache, transport=transport, **options)


def rows(prices: TiingoPrices) -> list[Row]:
    table = pa.Table.from_batches(prices.fetch(), SOURCE_SCHEMA)
    validate(table, schema=SOURCE_SCHEMA)
    return table.to_pylist()


def pick(table: list[Row], field: str) -> list[tuple[date, float]]:
    return [(row["valid_from"], row["value"]) for row in table if row["field"] == field]


def entry(day: str = "2024-03-06", **changes: Any) -> Row:
    plain = {"close": 10.0, "volume": 5, "divCash": 0.0, "splitFactor": 1.0}
    return {"date": f"{day}T00:00:00.000Z", **plain, **changes}


# Rows


def test_prices_are_stored_as_they_were_traded(tmp_path: Path) -> None:
    table = rows(source(Tiingo(), tmp_path))
    days = [date(2024, 3, day) for day in (6, 7, 8, 11)]
    assert pick(table, "close") == list(zip(days, [102.0, 51.0, 50.5, 50.0], strict=True))
    assert pick(table, "volume") == list(zip(days, [1000, 2600, 2100, 0], strict=True))


def test_a_price_is_known_at_eight_in_the_evening(tmp_path: Path) -> None:
    table = rows(source(Tiingo(), tmp_path))
    close = {row["valid_from"]: row for row in table if row["field"] == "close"}
    assert close[date(2024, 3, 8)] == {
        "entity_id": "AAA", "field": "close", "value": 50.5, "source": "tiingo",
        "valid_from": date(2024, 3, 8), "valid_to": date(2024, 3, 9),
        "known_at": datetime(2024, 3, 9, 1, tzinfo=UTC),
    }  # fmt: skip
    # Clocks went forward on 10 March.
    assert close[date(2024, 3, 11)]["known_at"] == datetime(2024, 3, 12, 0, tzinfo=UTC)


def test_a_split_is_an_event_on_its_ex_date(tmp_path: Path) -> None:
    (split,) = [row for row in rows(source(Tiingo(), tmp_path)) if row["field"] == "split"]
    assert split == {
        "entity_id": "AAA", "field": "split", "value": 2.0, "source": "tiingo",
        "valid_from": date(2024, 3, 7), "valid_to": None,
        "known_at": datetime(2024, 3, 7, 14, 30, tzinfo=UTC),
    }  # fmt: skip


def test_a_dividend_is_an_event_on_its_ex_date(tmp_path: Path) -> None:
    (paid,) = [row for row in rows(source(Tiingo(), tmp_path)) if row["field"] == "dividend"]
    assert (paid["value"], paid["valid_from"]) == (0.25, date(2024, 3, 11))
    assert paid["known_at"] == datetime(2024, 3, 11, 13, 30, tzinfo=UTC)


def test_a_day_without_a_price_is_skipped_and_counted(tmp_path: Path) -> None:
    body = json.dumps([entry(), entry("2024-03-07", close=0), entry("2024-03-08", close=None)])
    prices = source(Tiingo(body.encode()), tmp_path)
    assert pick(rows(prices), "close") == [(date(2024, 3, 6), 10.0)]
    assert pick(rows(prices), "volume") == [(date(2024, 3, 6), 5)]
    assert prices.skipped == {"without a price": 2}


def test_a_missing_volume_is_not_zero(tmp_path: Path) -> None:
    body = json.dumps([entry(volume=None), entry("2024-03-07", volume=0)]).encode()
    table = rows(source(Tiingo(body), tmp_path))
    assert len(pick(table, "close")) == 2
    assert pick(table, "volume") == [(date(2024, 3, 7), 0)]


def test_no_prices_in_the_range_gives_no_rows(tmp_path: Path) -> None:
    assert rows(source(Tiingo(b"[]"), tmp_path)) == []


@pytest.mark.parametrize(
    "body",
    [
        "maintenance",
        '{"detail": "Something else"}',
        "{}",
        json.dumps([{"date": "2024-03-06"}]),
        json.dumps([entry(close="ten")]),
        json.dumps([entry(close=float("nan"))]),
        json.dumps([entry(volume=-1)]),
        json.dumps([entry(divCash=-1)]),
        json.dumps([entry(splitFactor=0)]),
        json.dumps([entry(), entry()]),
        json.dumps([entry("2024-03-12")]),  # after the end, so perhaps not final yet
        json.dumps([entry("yesterday")]),
    ],
)
def test_an_answer_it_does_not_understand_is_refused(tmp_path: Path, body: str) -> None:
    with pytest.raises(InvalidResponse, match="AAA"):
        rows(source(Tiingo(body.encode()), tmp_path))
    assert not any(path.is_file() for path in tmp_path.rglob("*"))


# Requests


def test_one_request_for_each_ticker(tmp_path: Path) -> None:
    tiingo = Tiingo()
    prices = source(tiingo, tmp_path, "AAA", "BRK-B")
    assert tiingo.requests == []
    assert {row["entity_id"] for row in rows(prices)} == {"AAA", "BRK-B"}
    assert prices.raw() == {"prices/AAA.json": MADE_UP, "prices/BRK-B.json": MADE_UP}
    assert [str(request.url) for request in tiingo.requests] == [
        f"https://api.tiingo.com/tiingo/daily/{ticker}/prices"
        "?startDate=2024-03-06&endDate=2024-03-11"
        for ticker in ("AAA", "BRK-B")
    ]


def test_the_newest_day_by_default_is_yesterday(tmp_path: Path) -> None:
    tiingo = Tiingo(b"[]")
    rows(source(tiingo, tmp_path, start=None, end=None, today=date(2024, 3, 12)))
    assert dict(tiingo.requests[0].url.params) == {
        "startDate": "1960-01-01",
        "endDate": "2024-03-11",
    }


def test_today_is_refused_because_its_price_may_change(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="2024-03-11"):
        source(Tiingo(), tmp_path, end=END, today=END)
    with pytest.raises(ValueError, match="after it ends"):
        source(Tiingo(), tmp_path, start=END + timedelta(days=1))


@pytest.mark.parametrize("ticker", ["aapl", "../AAPL", "", "A/B"])
def test_tickers_are_plain_capitals(tmp_path: Path, ticker: str) -> None:
    with pytest.raises(ValueError, match="ticker"):
        source(Tiingo(), tmp_path, ticker)


@pytest.mark.parametrize(
    "refusal",
    [
        httpx.Response(429),
        httpx.Response(429, headers={"Retry-After": "30"}),
        httpx.Response(200, text="Error: You have run over your hourly request allocation."),
        httpx.Response(200, json={"detail": "You have run over your daily request allocation."}),
    ],
)
def test_stops_at_the_limit_and_carries_on_later(tmp_path: Path, refusal: httpx.Response) -> None:
    tickers = ("AAA", "BBB", "CCC", "DDD")
    tiingo = Tiingo(allowed=2)
    tiingo.refusal = refusal
    with pytest.raises(LimitReached, match="2 of 4") as caught:
        rows(source(tiingo, tmp_path, *tickers))
    assert tiingo.tickers == ["AAA", "BBB", "CCC"]  # asked once more, not again and again
    assert "again" in str(caught.value)

    later = Tiingo()
    table = rows(source(later, tmp_path, *tickers))
    assert later.tickers == ["CCC", "DDD"]
    assert {row["entity_id"] for row in table} == set(tickers)


def test_without_an_end_the_message_says_how_to_carry_on_tomorrow(tmp_path: Path) -> None:
    tickers = ("AAA", "BBB", "CCC")
    first, second = date(2024, 3, 12), date(2024, 3, 13)
    with pytest.raises(LimitReached) as caught:
        rows(source(Tiingo(allowed=2), tmp_path, *tickers, end=None, today=first))
    message = str(caught.value)
    assert "tomorrow" not in message
    assert "--end 2024-03-11" in message

    same_day = Tiingo(allowed=0)
    with pytest.raises(LimitReached):
        rows(source(same_day, tmp_path, *tickers, end=None, today=first))
    assert same_day.tickers == ["CCC"]
    next_day = Tiingo()
    rows(source(next_day, tmp_path, *tickers, end=date(2024, 3, 11), today=second))
    assert next_day.tickers == ["CCC"]


def test_with_an_end_the_same_command_works_tomorrow(tmp_path: Path) -> None:
    with pytest.raises(LimitReached, match="or tomorrow, and it carries on") as caught:
        rows(source(Tiingo(allowed=0), tmp_path, end=END))
    assert "--end" not in str(caught.value)


def test_what_was_kept_is_only_for_the_same_range(tmp_path: Path) -> None:
    rows(source(Tiingo(), tmp_path))
    longer = Tiingo()
    rows(source(longer, tmp_path, start=START - timedelta(days=1)))
    assert longer.tickers == ["AAA"]


def test_a_file_that_was_cut_off_is_downloaded_again(tmp_path: Path) -> None:
    rows(source(Tiingo(), tmp_path))
    (kept,) = [path for path in tmp_path.rglob("*") if path.is_file()]
    kept.write_bytes(MADE_UP[:50])
    again = Tiingo()
    assert len(rows(source(again, tmp_path))) == 10
    assert again.tickers == ["AAA"]


def test_other_trouble_is_not_the_limit(tmp_path: Path) -> None:
    tiingo = Tiingo(allowed=0)
    tiingo.refusal = httpx.Response(404)
    with pytest.raises(FetchError, match="AAA") as caught:
        rows(source(tiingo, tmp_path))
    assert not isinstance(caught.value, LimitReached)


# The key


@pytest.mark.parametrize("value", [None, "", "  ", "two words", "a\nb"])
def test_a_missing_key_gives_one_clear_sentence(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, value: str | None
) -> None:
    monkeypatch.delenv("TIINGO_API_KEY")
    if value is not None:
        monkeypatch.setenv("TIINGO_API_KEY", value)
    with pytest.raises(MissingKey) as caught:
        source(Tiingo(), tmp_path)
    message = str(caught.value)
    assert "TIINGO_API_KEY" in message
    assert message.count(".") == 1
    assert message.endswith(".")


def test_the_key_goes_in_a_header_and_nowhere_else(tmp_path: Path) -> None:
    tiingo = Tiingo(allowed=1)
    prices = source(tiingo, tmp_path, "AAA", "BBB")
    with pytest.raises(LimitReached) as caught:
        rows(prices)
    assert tiingo.requests[0].headers["authorization"] == f"Token {KEY}"
    kept = [str(path) + path.read_text() for path in tmp_path.rglob("*") if path.is_file()]
    for text in (str(tiingo.requests[0].url), str(caught.value), repr(prices), *kept):
        assert KEY not in text


def test_it_is_a_source(tmp_path: Path) -> None:
    prices: Source = source(Tiingo(), tmp_path)
    assert prices.name == "tiingo"


def test_a_client_can_treat_too_many_requests_as_final() -> None:
    tiingo = Tiingo(allowed=0)
    http = HttpClient(per_second=1000, transport=httpx.MockTransport(tiingo), final={429})
    with pytest.raises(FetchError) as caught:
        http.get("https://example.test/a/b/c")
    assert caught.value.status == 429
    assert len(tiingo.requests) == 1
