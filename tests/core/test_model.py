"""What counts as a row, and what is refused."""

import math
from datetime import UTC, date, datetime, timedelta
from typing import Any

import pyarrow as pa
import pytest

from pitstore.errors import InvalidRows, UnknownField
from pitstore.model import FIELDS, SCHEMA, SORT_KEY, SOURCE_SCHEMA, Group, group_of, validate

CLOSE: dict[str, Any] = {
    "entity_id": "SYN000001",
    "field": "close",
    "value": 10.25,
    "valid_from": date(2018, 1, 16),
    "valid_to": date(2018, 1, 17),
    "known_at": datetime(2018, 1, 16, 23, tzinfo=UTC),
    "source": "synthetic",
    "ingest_id": "000001-synthetic-0a1b2c3d",
}


def table(*changes: dict[str, Any], schema: pa.Schema = SCHEMA) -> pa.Table:
    return pa.Table.from_pylist([CLOSE | change for change in changes], schema=schema)


def refused(rows: pa.Table, words: str) -> None:
    with pytest.raises(InvalidRows, match=words):
        validate(rows)


def test_columns_and_order() -> None:
    assert SCHEMA.names == list(CLOSE)
    assert SORT_KEY == ("entity_id", "field", "valid_from", "known_at", "ingest_id")
    assert SOURCE_SCHEMA.names == SCHEMA.names[:-1]


def test_groups() -> None:
    assert group_of("close") == Group("facts", "price")
    assert group_of("net_income_q") == Group("facts", "fundamental")
    assert group_of("fx_usdcad") == Group("facts", "fx")
    assert group_of("dividend") == Group("actions", "events")
    assert group_of("synth_all") == group_of("us_large") == Group("universe", "membership")
    assert len(FIELDS) == 9
    with pytest.raises(UnknownField, match="clsoe"):
        group_of("clsoe")


def test_good_rows_pass() -> None:
    validate(
        table(
            {},
            {"field": "volume", "value": 1000.0},
            {"value": None, "known_at": datetime(2018, 2, 1, tzinfo=UTC)},
            {"entity_id": "BRK.B", "valid_to": None},
            {"field": "shares_outstanding", "valid_from": date(2017, 12, 31), "valid_to": None},
        )
    )
    validate(table())


def test_rows_from_a_source_have_no_ingest_id_yet() -> None:
    rows = table({}).drop_columns(["ingest_id"])
    validate(rows, schema=SOURCE_SCHEMA)
    refused(rows, "ingest_id")


@pytest.mark.parametrize(
    ("column", "kind"),
    [
        ("value", pa.float32()),
        ("valid_from", pa.date64()),
        ("known_at", pa.timestamp("ms", "UTC")),
        ("known_at", pa.timestamp("us", "America/New_York")),
        ("entity_id", pa.large_string()),
    ],
)
def test_wrong_type(column: str, kind: pa.DataType) -> None:
    place = SCHEMA.get_field_index(column)
    refused(table({}).cast(SCHEMA.set(place, pa.field(column, kind))), column)


def test_time_without_a_zone() -> None:
    place = SCHEMA.get_field_index("known_at")
    naive = SCHEMA.set(place, pa.field("known_at", pa.timestamp("us")))
    refused(table({}).cast(naive), "time zone")


def test_missing_extra_or_moved_column() -> None:
    refused(table({}).drop_columns(["source"]), "source")
    refused(table({}).append_column("note", pa.array(["x"])), "note")
    refused(table({}).select(SCHEMA.names[::-1]), "order")


@pytest.mark.parametrize("value", [math.nan, math.inf, -math.inf])
def test_values_that_are_not_numbers(value: float) -> None:
    refused(table({}, {"field": "volume", "value": value}), "finite.*volume")


@pytest.mark.parametrize("column", sorted(set(SCHEMA.names) - {"value", "valid_to"}))
def test_only_the_value_and_the_end_may_be_missing(column: str) -> None:
    refused(table({}, {column: None}), f"{column}.*missing")


def test_unknown_field() -> None:
    with pytest.raises(UnknownField, match="clsoe"):
        validate(table({"field": "clsoe"}))


def test_known_before_it_happened() -> None:
    # Midnight at the start of 16 January in New York is 05:00 UTC.
    shares = {"field": "shares_outstanding", "valid_to": None}
    validate(table(shares | {"known_at": datetime(2018, 1, 16, 5, tzinfo=UTC)}))
    refused(
        table(shares | {"known_at": datetime(2018, 1, 16, 4, 59, tzinfo=UTC)}), "before valid_from"
    )


@pytest.mark.parametrize("field", ["close", "volume"])
def test_prices_known_before_they_are_published(field: str) -> None:
    # 18:00 in New York is 23:00 UTC in January and 22:00 in July.
    for day, hour in ((date(2018, 1, 16), 23), (date(2018, 7, 16), 22)):
        price = {"field": field, "valid_from": day, "valid_to": None}
        published = datetime(day.year, day.month, day.day, hour, tzinfo=UTC)
        validate(table(price | {"known_at": published}))
        validate(table(price | {"known_at": published + timedelta(days=30)}))
        for early in (timedelta(microseconds=1), timedelta(hours=12)):
            refused(table(price | {"known_at": published - early}), "before 18:00")


def test_exchange_rates_known_before_they_are_published() -> None:
    rate = {"entity_id": "USDCAD", "field": "fx_usdcad", "source": "boc"}
    rate |= {"ingest_id": "000001-boc-0a1b2c3d"}
    validate(table(rate | {"known_at": datetime(2018, 1, 16, 21, 30, tzinfo=UTC)}))
    refused(table(rate | {"known_at": datetime(2018, 1, 16, 21, 29, tzinfo=UTC)}), "before 16:30")


@pytest.mark.parametrize(
    ("field", "end"), [("net_income_fy", date(2019, 1, 1)), ("net_income_q", date(2018, 4, 1))]
)
def test_income_known_before_its_period_is_over(field: str, end: date) -> None:
    income = {"field": field, "valid_from": date(2018, 1, 1), "valid_to": end}
    # Midnight in New York is 05:00 UTC in winter and 04:00 on 1 April.
    over = datetime(end.year, end.month, end.day, 5 if end.month == 1 else 4, tzinfo=UTC)
    validate(table(income | {"known_at": over}))
    refused(table(income | {"known_at": over - timedelta(minutes=1)}), "before valid_to")
    refused(table(income | {"known_at": datetime(2018, 2, 1, tzinfo=UTC)}), "before valid_to")
    refused(table(income | {"known_at": over, "valid_to": None}), "no valid_to")


def test_actions_and_memberships_may_be_announced_early() -> None:
    early = {"valid_to": None, "known_at": datetime(2017, 11, 1, tzinfo=UTC)}
    validate(table({"field": "split", "value": 4.0} | early))
    validate(table({"field": "synth_all", "value": 1.0} | early))
    refused(table({"field": "shares_outstanding"} | early), "before valid_from")


def test_a_period_must_have_a_length() -> None:
    refused(table({"valid_to": date(2018, 1, 16)}), "valid_to")


@pytest.mark.parametrize("entity", ["", "aapl", "AAPL ", "../AAPL"])
def test_entities_are_tickers_in_capitals(entity: str) -> None:
    refused(table({"entity_id": entity}), "entity_id")


def test_a_source_only_sends_what_it_has_a_rule_for() -> None:
    boc = {"source": "boc", "ingest_id": "000001-boc-0a1b2c3d"}
    validate(table({"entity_id": "USDCAD", "field": "fx_usdcad"} | boc))
    refused(table(boc), "no rule")


@pytest.mark.parametrize(
    "ingest_id",
    ["1-synthetic-0a1b2c3d", "000001-synthetic-0A1B2C3D", "000001-tiingo-0a1b2c3d", "x"],
)
def test_ingest_id_names_its_source(ingest_id: str) -> None:
    refused(table({"ingest_id": ingest_id}), "ingest_id")


def test_the_same_key_twice_has_no_right_answer() -> None:
    refused(table({}, {"value": 11.0}), "twice")
    validate(table({}, {"value": 11.0, "ingest_id": "000002-synthetic-0a1b2c3d"}))
