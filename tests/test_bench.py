"""What the benchmark reports. Whether it's fast enough is for the docs, not for a test."""

from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import polars as pl
import pytest

from pitstore import bench
from pitstore.bench import (
    LAST_MOMENT,
    Answer,
    BenchRow,
    ScaleReport,
    as_markdown,
    measure,
    month_ends,
    run,
    scale,
)
from pitstore.errors import PitstoreError
from pitstore.features.materialize import evaluate_stored
from pitstore.policies import to_utc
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


def test_the_scale_test_times_each_question_both_ways(tmp_path: Path) -> None:
    # SYN000003 is delisted at the end of 2018. There were 251, 251 and 252 sessions.
    report = scale(entities=4, years=3, seed=7, repeats=1, folder=tmp_path)
    assert list(tmp_path.iterdir()) == []  # the store is gone
    assert [answer.question for answer in report.answers] == [
        "10 features of 3 entities at one moment",
        "`ret_252d_skip21` of 3 entities at one moment",
        "3 features of 3 entities at each of 12 month ends",
        "`close_adj` of one entity, 754 days",
    ]
    assert [answer.stored is None for answer in report.answers] == [False, False, False, True]
    # 10 at the last moment, and 3 at each month end, the last of which is that same moment.
    assert report.values_stored == 10 + 3 * 11
    assert report.rows == generate(7, 4, 3).num_rows
    assert 0 < report.derived_bytes < report.store_bytes
    assert report.peak_bytes > 50e6  # Python with these libraries is never smaller


def test_the_scale_test_deletes_its_store_after_an_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen: list[Path] = []

    def broken(*_: object, **__: object) -> None:
        seen.extend(tmp_path.iterdir())
        raise RuntimeError("stopped halfway")

    monkeypatch.setattr(bench, "materialize", broken)
    with pytest.raises(RuntimeError, match="halfway"):
        scale(entities=2, years=2, repeats=1, folder=tmp_path)
    assert len(seen) == 1  # there was something to delete
    assert list(tmp_path.iterdir()) == []


def test_stored_answers_that_differ_are_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def wrong(*arguments: Any) -> pl.DataFrame:
        return evaluate_stored(*arguments).head(1)

    monkeypatch.setattr(bench, "evaluate_stored", wrong)
    with pytest.raises(AssertionError, match="stored"):
        scale(entities=2, years=2, repeats=1, folder=tmp_path)


def test_month_ends_are_sessions() -> None:
    # 31 March 2019 was a Sunday, and 29 March the last session. In New York it was already
    # summer time then, but the moment is late enough in winter too.
    ends = month_ends(2019)
    assert len(ends) == 12
    assert ends[2] == datetime(2019, 3, 29, 23, tzinfo=UTC)
    assert ends[-1] == to_utc(LAST_MOMENT)


def test_the_scale_report_says_what_was_too_much() -> None:
    quick = BenchRow("both ways", None, 80.0, 40.0, 60.0)
    stored = BenchRow("both ways", None, 9.0, 4.0, 5.0)
    report = ScaleReport(
        entities=1000,
        years=25,
        rows=12_721_836,
        seconds={"make": 2.6, "append": 11.34},
        store_bytes=2_000_000_000,
        derived_bytes=1_500_000,
        values_stored=43,
        peak_bytes=7_990_000_000,
        answers=[Answer(quick, stored), Answer(BenchRow("one way", None, 90.0, 50.0, 70.0), None)],
    )
    lines = str(report).splitlines()
    assert "| both ways | 40 | 60 | 4 | 5 |" in lines
    assert "| one way | 50 | 70 | not stored | |" in lines
    assert "1000 entities, 25 years, 12.7 million rows. make 2.6 s, append 11.3 s." in lines
    assert "Store: 2000 MB, 1.5 MB of it 43 features stored. Below 2 GB: **missed**." in lines
    assert "Most memory used: 7.99 GB. Below 8 GB: met." in lines
