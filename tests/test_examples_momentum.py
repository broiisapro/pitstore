"""The momentum study gives one file per snapshot, and forgets nobody who was delisted."""

import hashlib
import importlib.util
import shutil
import subprocess
import sys
import tempfile
from datetime import date
from difflib import unified_diff
from pathlib import Path
from types import ModuleType
from typing import Any

import polars as pl
import pytest

from pitstore.calendars import trading_calendar
from pitstore.storage import open_storage
from pitstore.store import PitStore
from pitstore.synthetic import events, generate

STUDY = Path(__file__).parents[1] / "examples" / "momentum_study.py"
MARKET = {"seed": 7, "entities": 40, "years": 3}
GOLDEN = "4692aeaff27c925dc4dcaf2ca85d92fe63360d6953727e18bb7a0e65e937b30f"


@pytest.fixture(scope="module")
def study() -> ModuleType:
    spec = importlib.util.spec_from_file_location("momentum_study", STUDY)
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module  # dataclasses look their module up
    spec.loader.exec_module(module)
    return module


@pytest.fixture(scope="module")
def store(tmp_path_factory: pytest.TempPathFactory) -> tuple[Path, str]:
    root = tmp_path_factory.mktemp("momentum") / "store"
    storage = open_storage(str(root))
    storage.append("synthetic", generate(**MARKET))
    return root, storage.build()


@pytest.fixture(scope="module")
def result(study: ModuleType, store: tuple[Path, str]) -> Any:
    """The study itself, done once for every test that only reads it."""
    return study.run(str(store[0]), store[1])


def tree(folder: Path) -> dict[str, bytes]:
    return {path.name: path.read_bytes() for path in folder.iterdir()}


def require_same(first: Path, second: Path) -> None:
    """Fail with the lines that differ, and keep both folders: pytest deletes its own soon."""
    one, other = tree(first), tree(second)
    if one == other:
        return
    kept = Path(tempfile.mkdtemp(prefix="pitstore-differs-"))
    lines = [f"two runs differ; both are kept in {kept}"]
    for folder in (first, second):
        shutil.copytree(folder, kept / folder.name)
    for name in sorted({*one, *other}, key=lambda name: (name != "study.csv", name)):
        before, after = (files.get(name, b"").decode().splitlines() for files in (one, other))
        lines += unified_diff(
            before, after, f"{first.name}/{name}", f"{second.name}/{name}", n=0, lineterm=""
        )
    pytest.fail("\n".join(lines))


def test_a_difference_names_the_rows_and_keeps_both_folders(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))
    for name, companies in (("a", 40), ("b", 39)):
        (tmp_path / name).mkdir()
        (tmp_path / name / "study.csv").write_text(f"month,companies\nm1,40\nm2,{companies}\n")
        (tmp_path / name / "extra.txt").write_text(f"{companies}\n")
    require_same(tmp_path / "a", tmp_path / "a")
    with pytest.raises(pytest.fail.Exception) as failure:
        require_same(tmp_path / "a", tmp_path / "b")
    message = str(failure.value)
    assert "-m2,40\n+m2,39" in message
    assert "m1,40" not in message
    assert message.index("study.csv") < message.index("extra.txt")
    (kept,) = tmp_path.glob("pitstore-differs-*")
    assert str(kept) in message
    assert tree(kept / "a") == tree(tmp_path / "a")
    assert tree(kept / "b") == tree(tmp_path / "b")


def test_twice_from_one_id_gives_the_same_files(store: tuple[Path, str], tmp_path: Path) -> None:
    root, snapshot = store
    command = [sys.executable, STUDY, "--root", root, "--snapshot", snapshot, "--out"]
    runs = [
        subprocess.Popen(
            [*command, tmp_path / name],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        )
        for name in ("a", "b")
    ]  # fmt: skip
    printed = [run.communicate() for run in runs]
    assert [run.returncode for run in runs] == [0, 0], printed
    require_same(tmp_path / "a", tmp_path / "b")
    assert printed[0][0] == printed[1][0]
    first = tree(tmp_path / "a")
    assert sorted(first) == ["snapshot.txt", "study.csv", "summary.txt"]
    assert first["snapshot.txt"].decode() == f"{snapshot}\n"
    summary = first["summary.txt"].decode()
    assert "made-up data" in summary
    assert "nothing about real markets" in summary
    assert "a day later" in summary
    assert summary in printed[0][0]


def test_the_golden_hash(study: ModuleType, result: Any) -> None:
    """The same file on every machine. It changes with the synthetic data and the study."""
    content = study.files(result)["study.csv"]
    assert hashlib.sha256(content).hexdigest() == GOLDEN


def test_the_table(result: Any) -> None:
    table = result.table
    deciles = [f"decile_{n}" for n in range(1, 11)]
    assert table.columns == ["month", "prices_known", "companies", *deciles, "spread"]
    assert table["prices_known"].unique().sort().to_list() == ["a day later", "at 18:00"]
    # The signal goes back 252 sessions and 2017 had 251. The last month needs one after it.
    assert table["month"].min() == "2018-01-31"
    assert table["month"].max() == "2019-10-31"
    assert table.height == 2 * 22
    gap = table["decile_10"] - table["decile_1"] - table["spread"]
    assert gap.abs().max() < 1e-12


def test_one_month_worked_out_step_by_step(result: Any, store: tuple[Path, str]) -> None:
    root, snapshot = store
    pit = PitStore(root)
    asof = "2018-06-29T23:00:00Z"
    signals = pit.features(
        universe="synth_all", fields=["ret_252d_skip21"], asof=asof, snapshot=snapshot
    ).drop_nulls()
    best = signals.sort("ret_252d_skip21")["entity_id"].to_list()[-4:]
    assert signals.height == 40  # so a decile is four companies
    returns = []
    for entity in best:
        # Bought at the close of the session after the question, sold a month later.
        prices = pit.history(
            entity, "close_adj", "2018-07-02", "2018-08-01", asof="2018-08-01T23:00:00Z"
        )
        assert prices["day"].to_list()[0] == date(2018, 7, 2)
        returns.append(prices["value"].to_list()[-1] / prices["value"].to_list()[0] - 1)
    (row,) = result.table.filter(month="2018-06-29", prices_known="at 18:00").to_dicts()
    assert row["decile_10"] == pytest.approx(sum(returns) / 4)


def test_delisted_companies_are_in_the_months_before_they_left(
    result: Any, store: tuple[Path, str]
) -> None:
    members = {date.fromisoformat(month): names for month, names in result.companies.items()}
    pit = PitStore(store[0])
    gone = [event.entity_id for event in events(**MARKET) if event.kind == "delisting"]
    assert len(gone) == 2
    checked = 0
    for entity in gone:
        prices = pit.history(
            entity, "close", "2017-01-01", "2019-12-31", asof="2020-01-01T00:00:00Z"
        )
        last = prices["day"].max()
        assert isinstance(last, date)
        before = [month for month in members if month <= last]
        after = [month for month in members if month > last]
        assert after
        assert all(entity in members[month] for month in before)
        assert not any(entity in members[month] for month in after)
        checked += len(before)
    assert checked > 0


def test_every_month_is_the_last_session_of_its_month(result: Any) -> None:
    calendar = trading_calendar("XNYS")
    months = [date.fromisoformat(month) for month in result.companies]
    sessions = calendar.between(date(2017, 1, 1), date(2020, 1, 31))
    for month in months:
        following = sessions[sessions.index(month) + 1]
        assert following.month != month.month


def test_the_second_run_asks_a_day_earlier(
    study: ModuleType, result: Any, store: tuple[Path, str]
) -> None:
    order = study.ranked(PitStore(store[0]), store[1], study.moment(date(2018, 6, 28)))
    assert order != result.companies["2018-06-29"]
    (late,) = result.table.filter(month="2018-06-29", prices_known="a day later").to_dicts()
    earned = study.Prices(PitStore(store[0]), store[1], date(2017, 1, 1), date(2019, 12, 31))
    worst = [earned.earned(name, date(2018, 7, 2), date(2018, 8, 1)) for name in order[:4]]
    assert late["decile_1"] == pytest.approx(sum(worst) / 4)


def test_wrong_usage(store: tuple[Path, str], tmp_path: Path) -> None:
    root, _ = store
    done = subprocess.run(
        [sys.executable, STUDY, "--root", root, "--snapshot", "00000000", "--out", tmp_path / "x"],
        capture_output=True, text=True, check=False,
    )  # fmt: skip
    assert done.returncode == 2
    assert "Traceback" not in done.stderr
    assert "00000000" in done.stderr
    assert not (tmp_path / "x").exists()


def test_the_table_is_rounded_when_saved(study: ModuleType) -> None:
    result = study.Result(pl.DataFrame({"month": ["m"], "spread": [0.1 + 0.2]}), {}, "text\n", "id")
    assert study.files(result)["study.csv"] == b"month,spread\nm,0.3\n"
