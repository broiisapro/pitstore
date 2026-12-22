"""`pitstore query`: the answers of `PitStore`, printed or saved."""

import io
from pathlib import Path

import polars as pl
import pytest

from pitstore.repro import rounded, to_csv
from pitstore.store import PitStore
from tests.test_cli import a_data_file, pitstore

ASOF = "2018-06-29T22:00:00Z"
FIELDS = "close_adj,ret_21d,book_to_market"
QUERY = f"pitstore query --root ./store --universe synth_all --fields {FIELDS} --asof {ASOF}"


@pytest.fixture(scope="module")
def built(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """A folder with a store in it. The tests only read from it."""
    folder = tmp_path_factory.mktemp("query")
    ingest = "pitstore ingest synthetic --seed 7 --entities 20 --years 3"
    assert pitstore(f"{ingest} --root {folder}/store").exit_code == 0
    assert pitstore(f"pitstore build --root {folder}/store").exit_code == 0
    return folder


@pytest.fixture(autouse=True)
def folder(built: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.chdir(built)
    return built


@pytest.fixture
def answer() -> pl.DataFrame:
    return PitStore("store").features(universe="synth_all", fields=FIELDS.split(","), asof=ASOF)


def test_the_query_of_the_first_release(tmp_path: Path, answer: pl.DataFrame) -> None:
    snapshot = PitStore("store").resolve()
    command = (
        "pitstore query --root ./store --snapshot S1 --universe synth_all"
        " --fields close_adj,ret_21d,book_to_market --asof 2018-06-29T22:00:00Z"
        " --out /tmp/q1.parquet"
    )
    result = pitstore(command.replace("S1", snapshot).replace("/tmp", str(tmp_path)))
    assert (result.exit_code, result.stdout) == (0, "")
    assert snapshot in result.stderr
    found = pl.read_parquet(tmp_path / "q1.parquet")
    assert found.columns == ["entity_id", "close_adj", "ret_21d", "book_to_market"]
    assert found.height == 20
    assert found.equals(rounded(answer))


def test_prints_csv_without_a_file(answer: pl.DataFrame, tmp_path: Path) -> None:
    result = pitstore(QUERY)
    assert (result.exit_code, result.stdout) == (0, to_csv(answer))
    pitstore(f"{QUERY} --out {tmp_path}/q1.csv")
    assert (tmp_path / "q1.csv").read_text() == result.stdout


def test_named_entities_and_a_short_snapshot_id() -> None:
    snapshot = PitStore("store").resolve()
    result = pitstore(
        f"pitstore query --root ./store --snapshot {snapshot:.8} --entities SYN000003,SYN000001"
        f" --fields close --asof {ASOF}"
    )
    found = pl.read_csv(io.StringIO(result.stdout))
    assert found["entity_id"].to_list() == ["SYN000001", "SYN000003"]


def test_lookback_hides_old_values() -> None:
    result = pitstore(f"{QUERY.replace(FIELDS, 'close,book_equity')} --lookback 10")
    found = pl.read_csv(io.StringIO(result.stdout))
    assert found["close"].null_count() < 20
    assert found["book_equity"].null_count() == 20


def test_a_file_that_is_there_is_replaced(tmp_path: Path) -> None:
    target = tmp_path / "q1.csv"
    target.write_text("old")
    assert pitstore(f"{QUERY} --out {target}").exit_code == 0
    assert target.read_text().startswith("entity_id,")


@pytest.mark.parametrize(
    ("change", "words"),
    [
        (("--universe synth_all", ""), "either --universe or --entities"),
        (("synth_all", "synth_all --entities SYN000001"), "either --universe or --entities"),
        (("synth_all", "sp500"), "sp500"),
        (("ret_21d", "ret_22d"), "ret_22d"),
        ((FIELDS, ","), "--fields"),
        (("22:00:00Z", "22:00:00"), "no time zone"),
        ((ASOF, "yesterday"), "--asof"),
        ((ASOF, f"{ASOF} --lookback -1"), "--lookback"),
        ((ASOF, f"{ASOF} --snapshot 00000000"), "no snapshot '00000000'"),
        ((ASOF, f"{ASOF} --out q1.xlsx"), ".parquet or .csv"),
        (("./store", "./nowhere"), "no snapshot has been built"),
    ],
)
def test_wrong_usage(change: tuple[str, str], words: str) -> None:
    result = pitstore(QUERY.replace(*change))
    assert (result.exit_code, result.stdout) == (2, "")
    assert words in result.stderr
    assert not Path("q1.xlsx").exists()
    assert not Path("nowhere").exists()


def test_a_folder_that_is_not_there(tmp_path: Path) -> None:
    result = pitstore(f"{QUERY} --out {tmp_path}/none/q1.csv")
    assert (result.exit_code, result.stdout) == (1, "")
    assert result.stderr.splitlines()[-1].startswith("error: ")


def test_a_damaged_file_is_no_traceback(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.chdir(tmp_path)
    pitstore("pitstore ingest synthetic --seed 7 --entities 2 --years 2 --root ./store")
    pitstore("pitstore build --root ./store")
    for path in a_data_file(Path("store")).parents[1].rglob("*.parquet"):
        path.write_bytes(b"damaged")
    result = pitstore(QUERY)
    assert (result.exit_code, result.stdout) == (1, "")
    assert result.stderr.startswith("error: ")
    assert "snapshot verify" in result.stderr
