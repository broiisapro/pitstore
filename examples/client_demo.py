"""Ask a running pitstore server for a cross-section and a series, and print both.

Start the server first, on a store with synthetic data:

    uv run pitstore ingest synthetic --root ./store
    uv run pitstore build --root ./store
    uv run python -c "from pitstore.service import serve; serve('./store')"
    uv run python examples/client_demo.py

The address is http://127.0.0.1:8808 unless another one is given.
"""

import sys

import polars as pl

from pitstore.errors import PitstoreError
from pitstore.service import PitClient

ASOF = "2018-06-29T22:00:00Z"
FIELDS = ["close", "close_adj", "ret_21d", "book_to_market"]


def main(url: str) -> int:
    with PitClient(url) as pit:
        try:
            companies = pit.features(universe="synth_all", fields=FIELDS, asof=ASOF)
            if companies.is_empty():
                raise PitstoreError("the store has no synthetic companies on that day")
            first = companies["entity_id"][0]
            week = pit.history(first, "close_adj", "2018-06-25", "2018-06-29", asof=ASOF)
        except PitstoreError as error:
            print(
                f"{error}\nIs the server running on synthetic data? docs/service.md says how.",
                file=sys.stderr,
            )
            return 1
    print(f"Snapshot {pit.snapshot_id}")
    print(f"\nWhat was known on 29 June 2018 at 22:00 UTC, first 5 of {companies.height}:\n")
    with pl.Config(
        tbl_formatting="ASCII_MARKDOWN",
        tbl_hide_column_data_types=True,
        tbl_hide_dataframe_shape=True,
        float_precision=4,
    ):
        print(companies.head(5))
        print(f"\nThe last week of {first}, adjusted for splits and dividends:\n")
        print(week)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1] if len(sys.argv) > 1 else "http://127.0.0.1:8808"))
