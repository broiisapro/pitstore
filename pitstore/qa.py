"""The quality report: what a snapshot holds, and which rows were known too early.

`append` already refuses rows that break a known-at rule. This looks again at what is really
stored, with code of its own, so that one mistake can't hide in both places.
"""

from collections.abc import Callable, Iterator, Mapping
from dataclasses import dataclass
from datetime import date, datetime
from functools import partial

import polars as pl

from pitstore.calendars import trading_calendar
from pitstore.errors import PolicyError
from pitstore.interfaces import Storage
from pitstore.layout import GROUPS
from pitstore.model import FLOWS, MEMBERSHIP, Group
from pitstore.policies import Policies
from pitstore.storage import DamagedStore

SHOWN = 20
"""How many broken rows and entities with gaps the text names. `Report` has them all."""

_KEY = ("entity_id", "field", "valid_from")


@dataclass(frozen=True)
class FieldSummary:
    """One line of the table. `corrections` counts rows that changed an earlier one."""

    group: Group
    field: str
    rows: int
    entities: int
    first: date
    last: date
    corrections: int

    @property
    def name(self) -> str:
        return f"{self.group.dataset}/{self.group.group}/{self.field}"


@dataclass(frozen=True)
class Report:
    snapshot_id: str
    fields: list[FieldSummary]
    gaps: Mapping[str, int]
    """Sessions in New York without a close, between an entity's first and last one."""
    actions: Mapping[str, int]
    """Splits and dividends, each counted once however often it was corrected."""
    caveats: list[str]
    broken: list[str]
    """Rows that were known before their source's rule allows."""

    @property
    def ok(self) -> bool:
        return not self.broken

    def lines(self) -> list[str]:
        """The report as text."""
        return [
            f"snapshot {self.snapshot_id}",
            "",
            *_table(self.fields),
            "",
            f"corporate actions: {_counted(self.actions)}",
            *_named(
                f"sessions without a close: {sum(self.gaps.values())}",
                [f"{entity}: {count}" for entity, count in self.gaps.items()],
            ),
            *(f"caveat: {caveat}" for caveat in self.caveats),
            *_named(_verdict(len(self.broken)), self.broken),
        ]


def require_intact(storage: Storage, snapshot: str) -> None:
    """Raise `DamagedStore` unless every file of a snapshot is what it was."""
    problems = storage.verify(snapshot)
    if problems:
        raise DamagedStore(f"{problems[0]} ({len(problems)} in all, see `snapshot verify`)")


def check(storage: Storage, snapshot: str, policies: Policies | None = None) -> Report:
    """Look at every row of a snapshot. Raises `DamagedStore` if a file isn't what it was."""
    snapshot = storage.resolve(snapshot)
    require_intact(storage, snapshot)
    rules = policies or Policies.default()
    fields: list[FieldSummary] = []
    gaps: dict[str, int] = {}
    actions = {"split": 0, "dividend": 0}
    caveats: list[str] = []
    broken: list[str] = []
    for group in GROUPS:
        table = pl.from_arrow(storage.dataset(snapshot, *group).to_table())
        assert isinstance(table, pl.DataFrame)
        fields += _summaries(group, table)
        broken += _broken(group, table, rules)
        if group == MEMBERSHIP:
            caveats += _caveats(table)
        gaps |= _gaps(table.filter(pl.col("field") == "close"))
        for kind in actions:
            actions[kind] += table.filter(pl.col("field") == kind).select(_KEY).n_unique()
    return Report(snapshot, fields, gaps, actions, caveats, broken)


def _summaries(group: Group, table: pl.DataFrame) -> Iterator[FieldSummary]:
    ordered = table.sort(*_KEY, "known_at", "ingest_id")
    # The same value again, from a second download, corrects nothing.
    changed = pl.any_horizontal(
        pl.col(name).ne_missing(pl.col(name).shift(1).over(_KEY)) for name in ("value", "valid_to")
    )
    later = pl.col("entity_id").cum_count().over(_KEY) > 1
    summary = (
        ordered.with_columns((later & changed).alias("correction"))
        .group_by("field")
        .agg(
            pl.len().alias("rows"),
            pl.col("entity_id").n_unique().alias("entities"),
            pl.col("valid_from").min().alias("first"),
            pl.col("valid_from").max().alias("last"),
            pl.col("correction").sum().alias("corrections"),
        )
        .sort("field")
    )
    for line in summary.iter_rows(named=True):
        yield FieldSummary(group, **line)


def _gaps(closes: pl.DataFrame) -> dict[str, int]:
    """How many sessions each entity misses. Entities without gaps are left out."""
    if closes.is_empty():
        return {}
    calendar = trading_calendar("XNYS")
    sessions = pl.DataFrame({"valid_from": calendar.between(calendar.first, calendar.last)})
    missing = (
        closes.select("entity_id", "valid_from")
        .unique()
        .join(sessions.with_row_index("position"), on="valid_from")
        .group_by("entity_id")
        .agg(
            (pl.col("position").max().cast(pl.Int64) - pl.col("position").min() + 1 - pl.len())
            .cast(pl.Int64)
            .alias("missing")
        )
        .filter(pl.col("missing") > 0)
        .sort("entity_id")
    )
    return dict(missing.iter_rows())


def _caveats(members: pl.DataFrame) -> Iterator[str]:
    """Snapshots don't say which list of companies was used, so this fits any of them."""
    since = members.filter(pl.col("field") == "us_large")["valid_from"].min()
    if isinstance(since, date):
        yield (
            f"us_large counts its companies as known members since {since}, whenever the list was"
            " really made. Companies that had failed, shrunk or been bought by then are missing,"
            " so it has survivorship bias. Don't use it to judge whether a strategy would have"
            " worked."
        )


def _broken(group: Group, table: pl.DataFrame, rules: Policies) -> Iterator[str]:
    """Every row that a rule doesn't allow, in words, in a fixed order."""
    for (source, field), rows in sorted(table.group_by("source", "field")):
        rows = rows.sort(*_KEY, "known_at", "ingest_id")
        try:
            rule = rules.rule(source, group.group)
        except PolicyError as error:
            yield from (f"{_row(row)}: {error}" for row in rows.iter_rows(named=True))
            continue
        if rule.may_precede:
            continue
        limit = _moments(rows["valid_from"], partial(rules.earliest, source, group.group))
        if field in FLOWS:  # nobody knows the income of a period that isn't over
            over = _moments(rows["valid_to"], partial(rules.start_of_day, source, group.group))
            limit = pl.max_horizontal(limit, over)
        early = pl.col("known_at") < pl.col("earliest")
        unknown_end = pl.lit(field in FLOWS) & pl.col("valid_to").is_null()
        found = rows.with_columns(limit.alias("earliest")).filter(early | unknown_end)
        for row in found.iter_rows(named=True):
            if field in FLOWS and row["valid_to"] is None:
                yield f"{_row(row)}: it has no valid_to, so nobody can tell when it's over"
            else:
                yield f"{_row(row)}: earliest is {_utc(row['earliest'])}"


def _moments(days: pl.Series, moment: Callable[[date], datetime]) -> pl.Expr:
    """The moment that belongs to each day. Each different day is worked out once."""
    different = days.drop_nulls().unique()
    moments = pl.Series([moment(day) for day in different], dtype=pl.Datetime("us", "UTC"))
    return pl.lit(days).replace_strict(
        different, moments, default=None, return_dtype=pl.Datetime("us", "UTC")
    )


def _row(row: Mapping[str, object]) -> str:
    return (
        f"{row['entity_id']} {row['field']} of {row['valid_from']} "
        f"from {row['ingest_id']}, known at {_utc(row['known_at'])}"
    )


def _utc(moment: object) -> str:
    assert isinstance(moment, datetime)
    return moment.isoformat().replace("+00:00", "Z")


def _table(fields: list[FieldSummary]) -> list[str]:
    header = ("field", "rows", "entities", "first day", "last day", "corrections")
    cells = [
        (line.name, line.rows, line.entities, line.first, line.last, line.corrections)
        for line in fields
    ]
    text = [header, *(tuple(str(cell) for cell in line) for line in cells)]
    widths = [max(len(line[column]) for line in text) for column in range(len(header))]
    return [
        "  ".join(
            cell.rjust(width) if column else cell.ljust(width)
            for column, (cell, width) in enumerate(zip(line, widths, strict=True))
        )
        for line in text
    ]


def _counted(counts: Mapping[str, int]) -> str:
    return ", ".join(f"{count} {name}{'' if count == 1 else 's'}" for name, count in counts.items())


def _verdict(broken: int) -> str:
    if not broken:
        return "no row breaks a known-at rule"
    return f"{broken} row{' breaks' if broken == 1 else 's break'} a known-at rule:"


def _named(title: str, lines: list[str]) -> list[str]:
    """A title with the first lines below it, and how many more there are."""
    more = [f"  and {len(lines) - SHOWN} more"] if len(lines) > SHOWN else []
    return [title, *(f"  {line}" for line in lines[:SHOWN]), *more]
