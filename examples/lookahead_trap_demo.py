"""The same question answered the usual way and by pitstore, next to the right answer.

The usual way takes prices adjusted for every split there has been, and company figures
joined on the period they are about. Both come from a download made later, so they contain
what nobody knew at the time. Run it with `uv run python examples/lookahead_trap_demo.py`.
It exits with 1 if pitstore gets a value wrong.
"""

import sys
from datetime import UTC, date, datetime, timedelta
from tempfile import TemporaryDirectory

import pandas as pd
import pyarrow as pa

from pitstore.model import SOURCE_SCHEMA
from pitstore.policies import known_at_for
from pitstore.storage import open_storage
from pitstore.store import PitStore

MONDAY = date(2018, 6, 4)
CLOSES = {
    MONDAY: 100.0,
    date(2018, 6, 5): 102.0,
    date(2018, 6, 6): 51.5,  # the first day in new shares
    date(2018, 6, 7): 52.0,
}
SPLIT = {
    "ratio": 2.0,
    "ex_date": date(2018, 6, 6),
    "known": datetime(2018, 6, 5, 20, 30, tzinfo=UTC),
}
YEAR = (date(2017, 1, 1), date(2018, 1, 1))
REPORTS = {  # net income of 2017, in millions, by the moment it was filed
    datetime(2018, 2, 20, 21, 30, tzinfo=UTC): 120.0,
    datetime(2018, 8, 10, 20, 15, tzinfo=UTC): 80.0,  # restated
}

PRICE, INCOME = "close of 4 June, adjusted", "net income of 2017, in millions"
BEFORE = datetime(2018, 6, 4, 23, tzinfo=UTC)
AFTER = datetime(2018, 8, 31, 23, tzinfo=UTC)
BY_HAND = {
    # On Monday evening the split wasn't announced and the restatement was two months away.
    BEFORE: {PRICE: 100.0, INCOME: 120.0},
    # By the end of August both had happened. One old share is two new ones: 100 / 2 = 50.
    AFTER: {PRICE: 50.0, INCOME: 80.0},
}


def rows() -> pa.Table:
    """Everything that ever became known about ACME, with the moment it did."""

    def row(
        field: str, value: float, first: date, end: date | None, known: datetime
    ) -> dict[str, object]:
        return {
            "entity_id": "ACME", "field": field, "value": value, "valid_from": first,
            "valid_to": end, "known_at": known, "source": "synthetic",
        }  # fmt: skip

    return pa.Table.from_pylist(
        [
            *(
                row("close", close, day, day + timedelta(days=1),
                    known_at_for("synthetic", "price", day=day))
                for day, close in CLOSES.items()
            ),
            row("split", SPLIT["ratio"], SPLIT["ex_date"], None, SPLIT["known"]),
            *(row("net_income_fy", income, *YEAR, known) for known, income in REPORTS.items()),
        ],
        SOURCE_SCHEMA,
    )  # fmt: skip


def usual_way(table: pa.Table) -> dict[str, float]:
    """What a backtest reads for 4 June. It has no `asof`, so it can't tell when it's asked."""
    data = table.to_pandas().sort_values("known_at")
    prices = data[data["field"] == "close"].set_index("valid_from")["value"]
    splits = data[data["field"] == "split"].set_index("valid_from")["value"]
    adjusted = pd.Series(
        {day: close / splits[splits.index > day].prod() for day, close in prices.items()}
    )
    figures = data[data["field"] == "net_income_fy"].drop_duplicates("valid_from", keep="last")
    figures = figures.assign(period_end=pd.to_datetime(figures["valid_to"]))
    days = pd.DataFrame({"day": pd.to_datetime(adjusted.index), "close": adjusted.to_numpy()})
    joined = pd.merge_asof(days, figures, left_on="day", right_on="period_end").set_index("day")
    monday = joined.loc[pd.Timestamp(MONDAY)]
    return {PRICE: float(monday["close"]), INCOME: float(monday["value"])}


def with_pitstore(store: PitStore, asof: datetime) -> dict[str, float]:
    """The same two values as they were known at `asof`."""
    price = store.history("ACME", "close_adj", MONDAY, MONDAY, asof=asof)
    income = store.features(entities=["ACME"], fields=["net_income_fy"], asof=asof)
    return {PRICE: price["value"].item(), INCOME: income["net_income_fy"].item()}


def main() -> int:
    table = rows()
    usual = usual_way(table)
    problems = []
    with TemporaryDirectory() as folder:
        storage = open_storage(folder)
        storage.append("synthetic", table)
        storage.build()
        store = PitStore(folder)
        for asof, right in BY_HAND.items():
            print(f"\nWhat was known about ACME on {asof:%Y-%m-%d} at {asof:%H:%M} UTC?\n")
            print(f"{'':34}{'usual way':>10}{'pitstore':>10}{'by hand':>10}")
            for name, found in with_pitstore(store, asof).items():
                note = "  <- the usual way saw the future" if usual[name] != right[name] else ""
                if found != right[name]:
                    problems.append(f"pitstore says {found} for the {name} at {asof}")
                    note = "  <- WRONG"
                print(f"{name:34}{usual[name]:>10.2f}{found:>10.2f}{right[name]:>10.2f}{note}")
                if asof == BEFORE and usual[name] == found:
                    problems.append(f"the usual way doesn't differ for the {name}")
    print(
        "\nThe split was announced on 5 June and the income restated on 10 August. A backtest"
        "\nthat used either on 4 June traded on news from the future.\n"
    )
    for problem in problems:
        print(f"WRONG: {problem}")
    if not problems:
        print("pitstore matches every value worked out by hand.")
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main())
