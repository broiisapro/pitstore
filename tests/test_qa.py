"""The quality report counts what is in a snapshot and names rows known too early."""

from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any

import pyarrow as pa
import pytest

from pitstore.model import SOURCE_SCHEMA
from pitstore.policies import known_at_for
from pitstore.qa import SHOWN, Report, check
from pitstore.storage import DamagedStore, Store, open_storage
from pitstore.synthetic import events, generate

MARKET = {"seed": 7, "entities": 20, "years": 3}
MONDAY = date(2018, 6, 4)


def row(field: str, value: float | None, day: date, **others: Any) -> dict[str, Any]:
    """A valid row about AAA, unless `others` says something else."""
    group = {"close": "price", "fx_usdcad": "fx"}.get(field)
    known = known_at_for("synthetic", group, day=day) if group else None
    return {
        "entity_id": "AAA", "field": field, "value": value, "valid_from": day,
        "valid_to": None, "known_at": known, "source": "synthetic",
    } | others  # fmt: skip


def build(root: Path, *ingests: list[dict[str, Any]]) -> tuple[Store, str]:
    storage = open_storage(str(root))
    for rows in ingests:
        storage.append("synthetic", pa.Table.from_pylist(rows, SOURCE_SCHEMA))
    return storage, storage.build()


@pytest.fixture
def unchecked(monkeypatch: pytest.MonkeyPatch) -> None:
    """Lets rows into a store that it would refuse, as an older version might have."""
    monkeypatch.setattr("pitstore.storage.store.validate", lambda *_, **__: None)


@pytest.fixture(scope="module")
def market(tmp_path_factory: pytest.TempPathFactory) -> Report:
    storage = open_storage(str(tmp_path_factory.mktemp("market")))
    storage.append("synthetic", generate(**MARKET))
    return check(storage, storage.build())


def test_counts_match_the_generated_rows(market: Report) -> None:
    table = generate(**MARKET)
    found = {line.field: line for line in market.fields}
    assert set(found) == set(table["field"].to_pylist())
    assert sum(line.rows for line in market.fields) == table.num_rows
    close = [item for item in table.to_pylist() if item["field"] == "close"]
    assert found["close"].rows == len(close)
    assert found["close"].entities == 20
    assert found["close"].first == min(item["valid_from"] for item in close)
    assert found["close"].last == max(item["valid_from"] for item in close)
    assert found["close"].name == "facts/price/close"


def test_counts_the_planted_traps(market: Report) -> None:
    kinds = [event.kind for event in events(**MARKET)]
    found = {line.field: line for line in market.fields}
    # A restatement and a withdrawal are corrections, and so is the news that somebody left.
    assert found["net_income_fy"].corrections == kinds.count("restatement") == 1
    assert found["book_equity"].corrections == kinds.count("withdrawal") == 1
    assert found["synth_all"].corrections == kinds.count("delisting") == 1
    assert found["close"].corrections == 0
    (missing,) = (event for event in events(**MARKET) if event.kind == "missing_price")
    assert market.gaps == {missing.entity_id: 1}
    assert market.actions["split"] == found["split"].rows == 4
    assert market.actions["dividend"] == found["dividend"].rows


def test_a_clean_snapshot_is_fine(market: Report) -> None:
    assert market.ok
    assert market.broken == []
    assert market.lines()[-1] == "no row breaks a known-at rule"


def test_the_same_value_again_is_no_correction(tmp_path: Path) -> None:
    first, second = row("close", 10.0, MONDAY), row("close", 11.0, MONDAY + timedelta(days=1))
    changed = row("close", 12.0, MONDAY)
    storage, snapshot = build(tmp_path, [first], [first, second], [changed])
    (close,) = check(storage, snapshot).fields
    assert (close.rows, close.corrections) == (4, 1)


def test_gaps_count_sessions_and_not_days(tmp_path: Path) -> None:
    # From Friday 29 June to Friday 6 July 2018, with a weekend and Independence Day between.
    days = [date(2018, 6, 29), date(2018, 7, 2), date(2018, 7, 6)]
    storage, snapshot = build(tmp_path, [row("close", 10.0, day) for day in days])
    assert check(storage, snapshot).gaps == {"AAA": 2}


@pytest.mark.usefixtures("unchecked")
@pytest.mark.parametrize(
    ("bad", "words"),
    [
        (
            row("close", 10.0, MONDAY, known_at=datetime(2018, 6, 4, 21, 59, 59, tzinfo=UTC)),
            "earliest is 2018-06-04T22:00:00Z",
        ),
        (
            row(
                "net_income_fy", 5.0, date(2018, 1, 1),
                valid_to=date(2019, 1, 1), known_at=datetime(2018, 6, 1, 12, tzinfo=UTC),
            ),
            "earliest is 2019-01-01T05:00:00Z",
        ),
        (
            row("net_income_q", 5.0, MONDAY, known_at=datetime(2020, 1, 1, tzinfo=UTC)),
            "has no valid_to",
        ),
        (
            row(
                "book_equity", 5.0, MONDAY, source="boc",
                known_at=datetime(2020, 1, 1, tzinfo=UTC),
            ),
            "no rule says when",
        ),
    ],
)  # fmt: skip
def test_names_a_row_known_too_early(tmp_path: Path, bad: dict[str, Any], words: str) -> None:
    storage = open_storage(str(tmp_path))
    storage.append("synthetic", generate(seed=7, entities=2, years=2))
    storage.append(bad["source"], pa.Table.from_pylist([bad], SOURCE_SCHEMA))
    report = check(storage, storage.build())
    assert not report.ok
    (named,) = report.broken
    assert f"AAA {bad['field']} of {bad['valid_from']}" in named
    assert f"known at {bad['known_at']:%Y-%m-%dT%H:%M:%SZ}" in named
    assert "000002-" in named
    assert words in named
    assert f"  {named}" in report.lines()
    assert "1 row breaks a known-at rule:" in report.lines()


@pytest.mark.usefixtures("unchecked")
def test_a_long_list_is_cut_off_and_says_so(tmp_path: Path) -> None:
    early = datetime(2000, 1, 1, tzinfo=UTC)
    rows = [
        row("close", 10.0, MONDAY + timedelta(days=n), known_at=early) for n in range(SHOWN + 5)
    ]
    report = check(*build(tmp_path, rows))
    assert len(report.broken) == SHOWN + 5
    lines = report.lines()
    assert f"{SHOWN + 5} rows break a known-at rule:" in lines
    assert lines[-1] == "  and 5 more"


@pytest.mark.usefixtures("unchecked")
def test_actions_may_be_known_early(tmp_path: Path) -> None:
    early = datetime(2018, 1, 1, tzinfo=UTC)
    assert check(*build(tmp_path, [row("split", 2.0, MONDAY, known_at=early)])).ok


def test_warns_about_the_list_of_large_companies(tmp_path: Path, market: Report) -> None:
    member = row("us_large", 1.0, MONDAY, known_at=datetime(2018, 1, 1, tzinfo=UTC))
    report = check(*build(tmp_path, [member]))
    assert report.ok
    assert any("us_large" in line and "survivorship bias" in line for line in report.lines())
    assert not any("survivorship" in line for line in market.lines())


def test_refuses_a_damaged_snapshot(tmp_path: Path) -> None:
    storage, snapshot = build(tmp_path, [row("close", 10.0, MONDAY)])
    path = next((tmp_path / "data").rglob("*.parquet"))
    path.write_bytes(b"damaged")
    with pytest.raises(DamagedStore, match=path.name):
        check(storage, snapshot)
