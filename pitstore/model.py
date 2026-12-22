"""The one row shape that everything in the store has.

`valid_from` and `valid_to` say which period a value describes; `known_at` says when it
could first be known. A correction is a new row with a later `known_at`. A null value means
"withdrawn": the answer is then null, not the older value.
"""

import re
from collections.abc import Callable
from datetime import date, datetime
from functools import partial
from typing import Any, NamedTuple

import pyarrow as pa
import pyarrow.compute as pc

from pitstore.errors import InvalidRows, PolicyError, UnknownField
from pitstore.policies import Policies

SCHEMA = pa.schema(
    [
        ("entity_id", pa.string()),
        ("field", pa.string()),
        ("value", pa.float64()),
        ("valid_from", pa.date32()),
        ("valid_to", pa.date32()),  # the first day it no longer describes
        ("known_at", pa.timestamp("us", tz="UTC")),
        ("source", pa.string()),
        ("ingest_id", pa.string()),
    ]
)
SOURCE_SCHEMA = pa.schema([column for column in SCHEMA if column.name != "ingest_id"])
"""What a source hands over. The store adds the `ingest_id`."""

SORT_KEY = ("entity_id", "field", "valid_from", "known_at", "ingest_id")


class Group(NamedTuple):
    """Where a field is stored, such as `facts/price`."""

    dataset: str
    group: str


FIELDS = {
    "close": Group("facts", "price"),
    "volume": Group("facts", "price"),
    "shares_outstanding": Group("facts", "fundamental"),
    "book_equity": Group("facts", "fundamental"),
    "net_income_fy": Group("facts", "fundamental"),
    "net_income_q": Group("facts", "fundamental"),
    "fx_usdcad": Group("facts", "fx"),
    "split": Group("actions", "events"),
    "dividend": Group("actions", "events"),
}
FLOWS = frozenset({"net_income_fy", "net_income_q"})
"""Fields about a whole period, which nobody can know before `valid_to`."""

UNIVERSES = frozenset({"synth_all", "us_large"})
"""Universe names, listed so that a mistyped field isn't taken for a new universe."""

MEMBERSHIP = Group("universe", "membership")

_ENTITY = re.compile(r"[A-Z0-9][A-Z0-9.\-]*")
_INGEST_ID = re.compile(r"\d{6}-([a-z]+)-[0-9a-f]{8}")
_MAY_BE_NULL = {"value", "valid_to"}


def group_of(field: str) -> Group:
    """The dataset and group a field or universe belongs to."""
    if field in UNIVERSES:
        return MEMBERSHIP
    try:
        return FIELDS[field]
    except KeyError:
        raise UnknownField(f"unknown field {field!r}") from None


def validate(
    table: pa.Table, *, schema: pa.Schema = SCHEMA, policies: Policies | None = None
) -> None:
    """Raise `InvalidRows` or `UnknownField` unless every row follows the rules.

    Pass `schema=SOURCE_SCHEMA` for rows that have no `ingest_id` yet.
    """
    _check_columns(table, schema)
    for name in schema.names:
        if name not in _MAY_BE_NULL:
            _refuse_where(table, pc.is_null(table[name]), f"{name} is missing")
    _refuse_where(table, pc.invert(pc.is_finite(table["value"])), "value is not a finite number")
    _refuse_where(
        table,
        pc.less_equal(table["valid_to"], table["valid_from"]),
        "valid_to is not after valid_from",
    )
    for entity in pc.unique(table["entity_id"]).to_pylist():
        if not _ENTITY.fullmatch(entity):
            raise InvalidRows(f"entity_id {entity!r} is not a ticker in capitals")
    if "ingest_id" in schema.names:
        _check_ingest_ids(table)
    _check_known_at(table, policies or Policies.default())
    key = [name for name in SORT_KEY if name in schema.names]
    if table.group_by(key).aggregate([]).num_rows != table.num_rows:
        raise InvalidRows(f"the same {', '.join(key)} appears twice, so neither row is the answer")


def _check_columns(table: pa.Table, schema: pa.Schema) -> None:
    missing = [name for name in schema.names if name not in table.column_names]
    extra = [name for name in table.column_names if name not in schema.names]
    if missing or extra:
        raise InvalidRows(f"missing columns {missing}, unexpected columns {extra}")
    if table.column_names != schema.names:
        raise InvalidRows(f"columns are in the wrong order: {table.column_names}")
    for wanted, found in zip(schema, table.schema, strict=True):
        if found.type != wanted.type:
            if pa.types.is_timestamp(found.type) and found.type.tz is None:
                raise InvalidRows(f"{found.name} has no time zone; it must be UTC")
            raise InvalidRows(f"{found.name} is {found.type}, not {wanted.type}")


def _check_ingest_ids(table: pa.Table) -> None:
    pairs = table.group_by(["ingest_id", "source"]).aggregate([])
    for row in pairs.to_pylist():
        match = _INGEST_ID.fullmatch(row["ingest_id"])
        if match is None or match[1] != row["source"]:
            raise InvalidRows(f"ingest_id {row['ingest_id']!r} doesn't fit source {row['source']}")


def _check_known_at(table: pa.Table, policies: Policies) -> None:
    combinations = table.group_by(["source", "field"]).aggregate([]).to_pylist()
    for source, field in ((row["source"], row["field"]) for row in combinations):
        group = group_of(field).group
        try:
            rule = policies.rule(source, group)
        except PolicyError as error:
            raise InvalidRows(str(error)) from error
        if rule.may_precede:
            continue
        chosen = pc.and_(pc.equal(table["source"], source), pc.equal(table["field"], field))
        rows = table.filter(chosen)
        clock = f"{rule.time:%H:%M} on " if rule.time and not rule.moment else ""
        _refuse_before(
            rows,
            "valid_from",
            partial(policies.earliest, source, group),
            f"known_at is before {clock}valid_from",
        )
        if field in FLOWS:
            _refuse_where(rows, pc.is_null(rows["valid_to"]), f"{field} has no valid_to")
            _refuse_before(
                rows,
                "valid_to",
                partial(policies.start_of_day, source, group),
                "known_at is before valid_to, when its period is over",
            )


def _refuse_before(
    rows: pa.Table, column: str, moment: Callable[[date], datetime], problem: str
) -> None:
    """Refuse rows known before the moment that belongs to the day in `column`."""
    days = pc.unique(rows[column])
    moments = pa.array([moment(day) for day in days.to_pylist()], SCHEMA.field("known_at").type)
    limit = pc.take(moments, pc.index_in(rows[column], value_set=days))
    _refuse_where(rows, pc.less(rows["known_at"], limit), problem)


def _refuse_where(table: pa.Table, bad: Any, problem: str) -> None:
    """Show the first bad row. Null in `bad` means there was nothing to compare."""
    first = pc.index(bad, True).as_py()
    if first >= 0:
        row = table.slice(first, 1).to_pylist()[0]
        raise InvalidRows(f"{problem}: {row}")
