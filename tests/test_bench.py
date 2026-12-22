"""What the benchmark reports. Whether it's fast enough is for the docs, not for a test."""

from pathlib import Path

import pytest

from pitstore.bench import BenchRow, as_markdown, measure, run
from pitstore.errors import PitstoreError
from pitstore.storage import open_storage
from pitstore.synthetic import generate


def test_the_first_run_is_kept_apart() -> None:
    # Seconds the clock shows before and after each of six runs: 90, 10, 30, 20, 50, 40 ms.
    ticks = iter([0, 0.09, 1, 1.01, 2, 2.03, 3, 3.02, 4, 4.05, 5, 5.04])
    calls: list[int] = []
    row = measure("x", lambda: calls.append(1), target_ms=45, repeats=5, clock=lambda: next(ticks))
    assert len(calls) == 6
    assert (row.first_ms, row.median_ms, row.worst_ms) == pytest.approx((90, 30, 50))


def test_a_missed_target_is_shown() -> None:
    rows = [
        BenchRow("quick", 100.0, 200.0, 20.0, 150.0),
        BenchRow("slow", 100.0, 200.0, 100.0, 150.0),
        BenchRow("extra", None, 200.0, 20.0, 150.0),
    ]
    assert [row.met for row in rows] == [True, False, None]
    lines = as_markdown(rows).splitlines()
    assert lines[2] == "| quick | 200 | 20 | 150 | below 100: met |"
    assert lines[3] == "| slow | 200 | 100 | 150 | below 100: **missed** |"
    assert lines[4] == "| extra | 200 | 20 | 150 | none |"


def test_it_says_how_much_it_really_measured(tmp_path: Path) -> None:
    storage = open_storage(str(tmp_path))
    storage.append("synthetic", generate(7, 3, 2))
    storage.build()
    rows = run(str(tmp_path), repeats=2)  # one of the three was delisted before the end
    names = [row.question for row in rows]
    assert names == [
        "10 features of 2 entities at one moment",
        "8 stored fields of 2 entities at one moment",
        "`close_adj` of one entity, 503 days",
        "`close` of one entity, 503 days",
    ]
    assert [row.target_ms for row in rows] == [300, None, 100, None]
    assert all(0 < row.median_ms <= row.worst_ms for row in rows)


def test_a_store_without_members_is_refused(tmp_path: Path) -> None:
    with pytest.raises(PitstoreError):
        run(str(tmp_path / "nothing"))
    storage = open_storage(str(tmp_path))
    storage.append("synthetic", generate(7, 1, 2))
    storage.build()
    with pytest.raises(ValueError, match="ingest synthetic"):
        run(str(tmp_path), asof="2001-01-01T00:00:00Z")
