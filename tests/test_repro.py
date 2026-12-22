"""Results are saved the same way every time."""

import hashlib
import io
import math

import polars as pl
import pyarrow.parquet as pq
import pytest

from pitstore.repro import UnknownFormat, rounded, to_csv, to_file

RESULT = pl.DataFrame(
    {
        "entity_id": ["AAA", "BBB", "CCC", "DDD"],
        "ret_21d": [0.1 + 0.2, None, -1 / 3, -0.0],
        "mkt_cap": [123_456_789_012.5, 5.0, 1e-20 / 3, None],
    }
)


def test_rounds_to_ten_significant_digits() -> None:
    assert rounded(RESULT)["ret_21d"].to_list() == [0.3, None, -0.3333333333, 0.0]
    assert rounded(RESULT)["mkt_cap"].to_list() == [123_456_789_000.0, 5.0, 3.333333333e-21, None]
    assert math.copysign(1, rounded(RESULT)["ret_21d"][3]) == 1
    assert rounded(RESULT).schema == RESULT.schema


def test_the_last_bits_do_not_show() -> None:
    nudged = RESULT.with_columns(
        pl.Series("ret_21d", [math.nextafter(0.1 + 0.2, 1), None, math.nextafter(-1 / 3, 0), 0.0])
    )
    assert not nudged.equals(RESULT)
    for name in ("a.csv", "a.parquet"):
        assert to_file(nudged, name) == to_file(RESULT, name)


def test_csv() -> None:
    assert to_csv(RESULT).splitlines()[:3] == [
        "entity_id,ret_21d,mkt_cap", "AAA,0.3,123456789000.0", "BBB,,5.0",
    ]  # fmt: skip
    assert to_file(RESULT, "x.CSV").decode() == to_csv(RESULT)


def test_parquet_has_the_same_values() -> None:
    found = pq.read_table(io.BytesIO(to_file(RESULT, "folder/x.parquet")))
    assert found.to_pylist() == rounded(RESULT).to_dicts()


def test_a_result_without_rows() -> None:
    empty = RESULT.clear()
    assert to_csv(empty) == "entity_id,ret_21d,mkt_cap\n"
    assert pq.read_table(io.BytesIO(to_file(empty, "x.parquet"))).num_rows == 0


def test_golden_files() -> None:
    """The same bytes on every machine. The Parquet one changes with PyArrow."""
    hashes = [
        hashlib.sha256(to_file(RESULT, name)).hexdigest()[:16] for name in ("x.csv", "x.parquet")
    ]
    assert hashes == ["4ac86076e93835a4", "69b2fbabea4f318a"]


@pytest.mark.parametrize("name", ["result", "result.xlsx", "parquet"])
def test_other_formats_are_refused(name: str) -> None:
    with pytest.raises(UnknownFormat, match=r"\.parquet or \.csv"):
        to_file(RESULT, name)
