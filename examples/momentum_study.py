"""Do last year's winners go on winning? A study that can be run again from a snapshot id.

On the last session of each month it ranks the members of `synth_all` by their return over
the past year without its last month, `ret_252d_skip21`, and puts them in ten groups. The
result is what each group earned in the month that followed.

    uv run pitstore ingest synthetic --seed 7 --entities 200 --years 15 --root ./store
    uv run pitstore build --root ./store
    uv run python examples/momentum_study.py --root ./store --snapshot <id> --out study

The market is made up, so the numbers say nothing about real ones. What the study shows is
how to do one without seeing the future, and how much depends on when prices are known.
"""

import argparse
import sys
from bisect import bisect_right
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from math import fsum
from pathlib import Path

import polars as pl
import pyarrow.compute as pc

from pitstore.calendars import trading_calendar
from pitstore.errors import PitstoreError
from pitstore.qa import require_intact
from pitstore.repro import rounded, save, to_csv
from pitstore.storage import open_storage
from pitstore.store import PitStore

UNIVERSE, SIGNAL, GROUPS = "synth_all", "ret_252d_skip21", 10
EVENING = time(23)
"""In UTC. Closes are known at 18:00 in New York, which is 22:00 or 23:00."""

RULES = {"at 18:00": timedelta(0), "a day later": timedelta(days=1)}
"""When a close is known. If it's a day later, today's question gets yesterday's answer."""


@dataclass(frozen=True)
class Result:
    table: pl.DataFrame
    companies: Mapping[str, list[str]]
    """Who was ranked in each month, with closes known at 18:00."""
    summary: str
    snapshot: str


class Prices:
    """What a share was worth on any day, adjusted for splits and dividends.

    This is the outcome and not the signal, so it's read with everything that's known at the
    end. A company that stops trading keeps its last price.
    """

    def __init__(self, store: PitStore, snapshot: str, first: date, last: date) -> None:
        self._store, self._snapshot = store, snapshot
        self._range = first, last
        self._series: dict[str, tuple[list[date], list[float]]] = {}

    def earned(self, entity: str, bought: date, sold: date) -> float:
        return self._on(entity, sold) / self._on(entity, bought) - 1

    def _on(self, entity: str, day: date) -> float:
        if entity not in self._series:
            end = moment(self._range[1] + timedelta(days=1))
            series = self._store.history(
                entity, "close_adj", *self._range, asof=end, snapshot=self._snapshot
            ).drop_nulls()
            self._series[entity] = series["day"].to_list(), series["value"].to_list()
        days, values = self._series[entity]
        return values[bisect_right(days, day) - 1]


def moment(day: date) -> datetime:
    return datetime.combine(day, EVENING, UTC)


def month_ends(sessions: list[date]) -> list[int]:
    """The positions of the last session of each month that has a session after it."""
    return [
        n
        for n, (day, following) in enumerate(zip(sessions, sessions[1:], strict=False))
        if day.month != following.month
    ]


def ranked(store: PitStore, snapshot: str, asof: datetime) -> list[str]:
    """The members with a signal, from the worst past year to the best."""
    answer = store.features(universe=UNIVERSE, fields=[SIGNAL], asof=asof, snapshot=snapshot)
    # Rounded, so that the last bits of a sum can't change the order on another machine.
    return rounded(answer).drop_nulls().sort(SIGNAL, "entity_id")["entity_id"].to_list()


def run(root: str, snapshot: str) -> Result:
    storage = open_storage(root)
    snapshot = storage.resolve(snapshot)
    require_intact(storage, snapshot)
    days = storage.dataset(snapshot, "facts", "price").to_table(["valid_from"])["valid_from"]
    if not len(days):
        raise ValueError("the snapshot has no prices")
    first, last = pc.min_max(days).as_py().values()
    sessions = trading_calendar("XNYS").between(first, last)
    store = PitStore(root)
    prices = Prices(store, snapshot, first, last)

    ends = month_ends(sessions)
    lines, companies = [], {}
    places: dict[str, dict[tuple[str, str], int]] = {rule: {} for rule in RULES}
    for this, following in zip(ends, ends[1:], strict=False):
        month = sessions[this].isoformat()
        # The close that the ranking uses is known after trading ends, so nobody can buy at
        # it. The first chance is the next session.
        bought, sold = sessions[this + 1], sessions[following + 1]
        for rule, delay in RULES.items():
            order = ranked(store, snapshot, moment(sessions[this]) - delay)
            if len(order) < GROUPS:  # the first year has no past year
                continue
            earned: list[list[float]] = [[] for _ in range(GROUPS)]
            for place, entity in enumerate(order):
                group = place * GROUPS // len(order)
                earned[group].append(prices.earned(entity, bought, sold))
                places[rule][month, entity] = group
            means = [fsum(group) / len(group) for group in earned]
            lines.append([month, rule, len(order), *means, means[-1] - means[0]])
            if not delay:
                companies[month] = order
    if not lines:
        raise ValueError(f"{UNIVERSE} needs {GROUPS} companies with more than a year of prices")
    names = [f"decile_{n}" for n in range(1, GROUPS + 1)]
    table = pl.DataFrame(
        lines, ["month", "prices_known", "companies", *names, "spread"], orient="row"
    )
    return Result(table, companies, summary(table, places, snapshot), snapshot)


def summary(
    table: pl.DataFrame, places: Mapping[str, Mapping[tuple[str, str], int]], snapshot: str
) -> str:
    months = table["month"].unique().sort()
    spreads = []
    for rule in RULES:
        found = table.filter(prices_known=rule)["spread"].to_list()
        mean = fsum(found) / len(found) if found else 0.0
        spreads.append(f"  closes known {rule:<12} {mean:+.4%} a month")
    on_time, late = places.values()
    both = on_time.keys() & late.keys()
    moved = sum(on_time[key] != late[key] for key in both)
    return "\n".join(
        [
            f"Momentum by {SIGNAL}, {len(months)} months from {months[0]} to {months[-1]}",
            f"Snapshot {snapshot}",
            "",
            "What the best tenth earned more than the worst tenth, on average:",
            *spreads,
            "",
            f"With closes known a day later, {moved} of {len(both)} rankings put a company in",
            "another tenth. The companies and the prices they were bought at are the same.",
            "",
            "This is made-up data with random returns. It says nothing about real markets, and",
            "there are no trading costs in it.",
            "",
        ]
    )


def files(result: Result) -> dict[str, bytes]:
    return {
        "study.csv": to_csv(result.table).encode(),
        "summary.txt": result.summary.encode(),
        "snapshot.txt": f"{result.snapshot}\n".encode(),
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="A momentum study on synthetic data.")
    parser.add_argument("--root", required=True, help="the folder of the store")
    parser.add_argument("--snapshot", required=True, help="a snapshot id or its start")
    parser.add_argument("--out", required=True, type=Path, help="the folder for the result")
    options = parser.parse_args()
    try:
        result = run(options.root, options.snapshot)
        save(files(result), options.out)
    except (PitstoreError, ValueError) as error:
        parser.error(str(error))
    print(result.summary, end="")
    return 0


if __name__ == "__main__":
    sys.exit(main())
