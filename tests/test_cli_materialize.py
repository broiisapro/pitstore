"""`pitstore materialize` and `pitstore bench`."""

from pathlib import Path

import pyarrow.compute as pc
import pytest

from pitstore.storage import open_storage
from pitstore.synthetic import generate
from tests.test_cli import INGEST, pitstore
from tests.test_cli_query import FIELDS

JUNE, JULY = "2018-06-29T22:00:00Z", "2018-07-31T22:00:00Z"
STORE = "pitstore materialize --root ./store --fields ret_21d,book_to_market"


@pytest.fixture
def snapshot(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> str:
    """The id of a small snapshot in ./store."""
    monkeypatch.chdir(tmp_path)
    pitstore(INGEST)
    return pitstore("pitstore build --root ./store").stdout.strip()


def test_stores_features_once(snapshot: str) -> None:
    question = f"pitstore query --root ./store --universe synth_all --fields {FIELDS} --asof {JUNE}"
    before = pitstore(question).stdout
    result = pitstore(f"{STORE} --asof {JUNE},{JULY}")
    assert (result.exit_code, result.stdout) == (
        0,
        f"snapshot {snapshot}: calculated 4, already there 0\n",
    )
    assert len(list(Path("store/derived").rglob("*.parquet"))) == 4
    again = pitstore(f"{STORE} --asof {JULY} --snapshot {snapshot:.8}")
    assert again.stdout == f"snapshot {snapshot}: calculated 0, already there 2\n"
    assert pitstore(question).stdout == before


@pytest.mark.parametrize(
    ("options", "words"),
    [
        (f"--fields ret_21d --asof {JUNE},2018-07-31T22:00:00", "time zone"),
        ("--fields ret_21d --asof yesterday", "--asof"),
        ("--fields ret_21d --asof ,", "name at least one"),
        (f"--fields ret_21d,ret_21 --asof {JUNE}", "ret_21"),
        (f"--fields close --asof {JUNE}", "close"),
        (f"--fields ret_21d --asof {JUNE} --snapshot 0123456789", "no snapshot '0123456789'"),
        ("--fields ret_21d", "--asof"),
        (f"--asof {JUNE}", "--fields"),
    ],
)
def test_wrong_usage(snapshot: str, options: str, words: str) -> None:
    result = pitstore(f"pitstore materialize --root ./store {options}")
    assert (result.exit_code, result.stdout) == (2, "")
    assert words in result.stderr
    assert not Path("store/derived").exists()


def test_bench_prints_a_table(snapshot: str) -> None:
    result = pitstore("pitstore bench --root ./store")
    assert result.exit_code == 0
    head, line, *rows = result.stdout.splitlines()
    assert head.startswith("| Question |")
    assert set(line) == {"|", "-"}
    assert len(rows) == 4
    assert "features of 2 entities at one moment" in rows[0]


@pytest.mark.parametrize(
    ("root", "words"),
    [("./nowhere", "no snapshot has been built"), ("ftp://host/store", "local folder")],
)
def test_bench_needs_a_store(root: str, words: str) -> None:
    result = pitstore(f"pitstore bench --root {root}")
    assert (result.exit_code, result.stdout) == (2, "")
    assert words in result.stderr


def test_bench_of_a_store_without_companies(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    rows = generate(seed=7, entities=1, years=2)
    storage = open_storage("store")
    storage.append("synthetic", rows.filter(pc.equal(rows["field"], "close")))
    storage.build()
    result = pitstore("pitstore bench --root ./store")
    assert (result.exit_code, result.stdout) == (2, "")
    assert "synth_all has no members" in result.stderr
