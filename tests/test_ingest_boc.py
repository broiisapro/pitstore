"""USD/CAD from the Bank of Canada, checked against a recorded answer."""

import json
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any

import httpx
import pyarrow as pa
import pytest

from pitstore.ingest.boc import BankOfCanada
from pitstore.ingest.http import HttpClient, InvalidResponse
from pitstore.interfaces import Source
from pitstore.model import SOURCE_SCHEMA, validate

RECORDING = (Path(__file__).parent / "fixtures" / "boc" / "FXUSDCAD.json").read_bytes()


def source(
    body: bytes, requests: list[httpx.Request] | None = None, **options: Any
) -> BankOfCanada:
    def answer(request: httpx.Request) -> httpx.Response:
        if requests is not None:
            requests.append(request)
        return httpx.Response(200, content=body)

    http = HttpClient(per_second=1000, transport=httpx.MockTransport(answer))
    return BankOfCanada(http=http, **options)


def answer_with(*observations: object) -> bytes:
    return json.dumps({"observations": observations}).encode()


def day(text: str, value: object) -> dict[str, object]:
    return {"d": text, "FXUSDCAD": {"v": value}}


def rows(boc: BankOfCanada) -> pa.Table:
    return pa.Table.from_batches(boc.fetch(), SOURCE_SCHEMA)


def test_the_recording_gives_the_values_worked_out_by_hand() -> None:
    table = rows(source(RECORDING))
    validate(table, schema=SOURCE_SCHEMA)
    found = {row["valid_from"]: row for row in table.to_pylist()}
    # 16:30 in New York is 21:30 UTC in winter and 20:30 from 10 March 2024 on.
    by_hand = [
        (date(2024, 3, 4), date(2024, 3, 5), 1.3572, datetime(2024, 3, 4, 21, 30, tzinfo=UTC)),
        (date(2024, 3, 8), date(2024, 3, 9), 1.3471, datetime(2024, 3, 8, 21, 30, tzinfo=UTC)),
        (date(2024, 3, 11), date(2024, 3, 12), 1.3491, datetime(2024, 3, 11, 20, 30, tzinfo=UTC)),
        (date(2024, 3, 28), date(2024, 3, 29), 1.355, datetime(2024, 3, 28, 20, 30, tzinfo=UTC)),
        (date(2024, 4, 5), date(2024, 4, 6), 1.3598, datetime(2024, 4, 5, 20, 30, tzinfo=UTC)),
    ]
    for first, end, rate, known_at in by_hand:
        assert found[first] == {
            "entity_id": "USDCAD", "field": "fx_usdcad", "value": rate, "valid_from": first,
            "valid_to": end, "known_at": known_at, "source": "boc",
        }  # fmt: skip
    # 25 weekdays from 4 March to 5 April, less Good Friday.
    assert table.num_rows == len(found) == 24


def test_a_holiday_is_a_day_without_a_rate() -> None:
    boc = source(RECORDING)
    assert boc.days_without_rate == (date(2024, 3, 29),)
    assert date(2024, 3, 29) not in rows(boc)["valid_from"].to_pylist()


@pytest.mark.parametrize(
    "empty",
    [
        day("2024-03-05", ""),
        day("2024-03-05", "  "),
        day("2024-03-05", None),
        {"d": "2024-03-05", "FXUSDCAD": {}},
        {"d": "2024-03-05"},
    ],
)
def test_an_empty_day_is_skipped_and_counted(empty: object) -> None:
    boc = source(answer_with(day("2024-03-04", "1.3572"), empty, day("2024-03-06", "1.3528")))
    assert rows(boc)["valid_from"].to_pylist() == [date(2024, 3, 4), date(2024, 3, 6)]
    assert boc.days_without_rate == (date(2024, 3, 5),)


def test_a_missing_day_is_counted_but_a_weekend_is_not() -> None:
    boc = source(answer_with(day("2024-03-07", "1.3474"), day("2024-03-12", "1.3499")))
    assert boc.days_without_rate == (date(2024, 3, 8), date(2024, 3, 11))


def test_a_single_empty_day_is_not_an_error() -> None:
    boc = source(answer_with(day("2024-03-05", "")))
    assert rows(boc).num_rows == 0
    assert boc.days_without_rate == (date(2024, 3, 5),)


def test_an_empty_range_gives_no_rows() -> None:
    boc = source(answer_with())
    assert rows(boc).num_rows == 0
    assert boc.days_without_rate == ()


@pytest.mark.parametrize(
    ("body", "problem"),
    [
        (b"<html>maintenance</html>", "JSON"),
        (b"[]", "observations"),
        (b'{"message": "hello"}', "observations"),
        (answer_with("text"), "observation"),
        (answer_with({"FXUSDCAD": {"v": "1.3"}}), "observation"),
        (answer_with(day("4 March", "1.3")), "observation"),
        (answer_with({"d": "2024-03-04", "FXUSDCAD": "1.3"}), "observation"),
        (answer_with(day("2024-03-04", "n/a")), "2024-03-04"),
        (answer_with(day("2024-03-04", "nan")), "2024-03-04"),
        (answer_with(day("2024-03-04", "0")), "2024-03-04"),
        (answer_with(day("2024-03-04", "1.3"), day("2024-03-04", "1.4")), "twice"),
        # The series was renamed: not a run of holidays.
        (answer_with({"d": "2024-03-04", "FXNEW": {"v": "1.3"}}), "FXUSDCAD"),
    ],
)
def test_an_answer_it_does_not_understand_is_refused(body: bytes, problem: str) -> None:
    with pytest.raises(InvalidResponse, match=problem):
        rows(source(body))


def test_asks_once_for_the_chosen_range() -> None:
    requests: list[httpx.Request] = []
    boc = source(RECORDING, requests, start=date(2024, 3, 4), end=date(2024, 4, 5))
    assert requests == []
    rows(boc)
    assert boc.raw() == {"FXUSDCAD.json": RECORDING}
    rows(boc)
    assert [str(request.url) for request in requests] == [
        "https://www.bankofcanada.ca/valet/observations/FXUSDCAD/json"
        "?start_date=2024-03-04&end_date=2024-04-05"
    ]


def test_asks_for_everything_by_default() -> None:
    requests: list[httpx.Request] = []
    source(RECORDING, requests).raw()
    assert requests[0].url.query == b""


def test_a_range_that_ends_before_it_starts_is_refused() -> None:
    with pytest.raises(ValueError, match="2024-03-05"):
        BankOfCanada(start=date(2024, 3, 5), end=date(2024, 3, 4))


def test_it_is_a_source() -> None:
    boc: Source = source(RECORDING)
    assert boc.name == "boc"
