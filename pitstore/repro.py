"""Results as files that are the same on every machine."""

import math
from pathlib import PurePath

import polars as pl

from pitstore.errors import PitstoreError
from pitstore.parquet import write_table

DIGITS = 10
"""Significant digits in a saved result. Processors can differ in the last bits of a sum."""


class UnknownFormat(PitstoreError, ValueError):
    """A file name that doesn't say Parquet or CSV."""


def rounded(result: pl.DataFrame) -> pl.DataFrame:
    """The result with every number rounded to `DIGITS` significant digits."""
    return result.with_columns(
        pl.Series(name, [_round(value) for value in result[name]], pl.Float64)
        for name, kind in result.schema.items()
        if kind == pl.Float64
    )


def to_csv(result: pl.DataFrame) -> str:
    """The rounded result as text. Null is an empty cell."""
    return rounded(result).write_csv()


def to_file(result: pl.DataFrame, name: str) -> bytes:
    """What a file with this name should hold: the rounded result as Parquet or CSV."""
    ending = PurePath(name).suffix.lower()
    if ending == ".csv":
        return to_csv(result).encode()
    if ending == ".parquet":
        # Through lists, because Arrow's own bytes can hold leftovers below a null.
        table = pl.DataFrame(rounded(result).to_dict(as_series=False), result.schema).to_arrow()
        return write_table(table, sort_key=result.columns[:1])
    raise UnknownFormat(f"{name!r} must end in .parquet or .csv")


def _round(value: float | None) -> float | None:
    # By way of decimal text, which Python rounds the same everywhere. Multiplying by a power
    # of ten would add errors of its own. Adding 0.0 turns -0.0 into 0.0.
    if value is None or not math.isfinite(value):
        return value
    return float(f"{value:.{DIGITS - 1}e}") + 0.0
