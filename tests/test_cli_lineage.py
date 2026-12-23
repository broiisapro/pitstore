"""`pitstore lineage` and `pitstore snapshot diff`: where an answer came from, and what's new."""

import shutil
from pathlib import Path

import pytest

from pitstore.storage import open_storage
from pitstore.synthetic import generate
from tests.test_cli import INGEST, installed, pitstore
from tests.test_cli_query import built, folder

__all__ = ["built", "folder"]  # a store with 20 companies in the current folder

EXAMPLE = Path(__file__).parents[1] / "examples" / "momentum_query.yaml"
QUESTION = "entities: [SYN000001]\nfields: [ret_21d, book_equity]\nasof: 2018-06-29T22:00:00Z\n"


@pytest.fixture
def question(tmp_path: Path) -> Path:
    path = tmp_path / "query.yaml"
    path.write_text(QUESTION)
    return path


def test_the_lineage_command_of_the_second_release(folder: Path) -> None:
    (folder / "examples").mkdir(exist_ok=True)
    shutil.copy(EXAMPLE, folder / "examples")
    snapshot = open_storage("store").resolve(None)
    command = (
        "uv run pitstore lineage --root ./store --snapshot S1 --query examples/momentum_query.yaml"
    )
    done = installed(command.replace("S1", snapshot))
    assert (done.returncode, done.stderr) == (0, "")
    lines = done.stdout.splitlines()
    assert lines[0] == f"snapshot {snapshot}"
    assert "  mkt_cap: close, shares_outstanding, split" in lines
    [ingest] = open_storage("store").ingests()
    assert f"  {ingest} (entities=20, seed=7, years=3)" in lines


def test_lineage_names_the_raw_files(
    question: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    storage = open_storage("other")
    storage.append("synthetic", generate(seed=7, entities=1, years=3), {"prices.json": b"{}"})
    snapshot = storage.build()
    result = pitstore(f"pitstore lineage --root ./other --query {question}")
    assert result.exit_code == 0
    [raw] = storage.record(storage.ingests()[0])["raw"]
    assert f"    {raw['path']} {raw['sha256']}" in result.stdout.splitlines()
    assert result.stdout.startswith(f"snapshot {snapshot}\n")


@pytest.mark.parametrize(
    ("options", "words"),
    [
        ("--query nowhere.yaml", "nowhere.yaml"),
        ("--query {question} --snapshot 0123456789", "no snapshot '0123456789'"),
        ("", "--query"),
    ],
)
def test_wrong_lineage(question: Path, options: str, words: str) -> None:
    result = pitstore(f"pitstore lineage --root ./store {options.format(question=question)}")
    assert (result.exit_code, result.stdout) == (2, "")
    assert words in result.stderr


def test_lineage_of_a_field_that_does_not_exist(question: Path) -> None:
    question.write_text(QUESTION.replace("ret_21d", "ret_21"))
    result = pitstore(f"pitstore lineage --root ./store --query {question}")
    assert (result.exit_code, result.stdout) == (2, "")
    assert "ret_21" in result.stderr


def test_diff_of_two_snapshots(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.chdir(tmp_path)
    ids = []
    for seed in (7, 8):
        pitstore(INGEST.replace("--seed 7", f"--seed {seed}"))
        ids.append(pitstore("pitstore build --root ./store").stdout.strip())
    old, new = ids
    result = pitstore(f"pitstore snapshot diff {old} {new:.8} --root ./store")
    assert result.exit_code == 0
    lines = result.stdout.splitlines()
    assert lines[:2] == [f"from {old}", f"to   {new}"]
    assert any(line.startswith("+ data/facts/price/") for line in lines)
    assert not any(line.startswith("- ") for line in lines)

    assert pitstore(f"pitstore snapshot diff {old} --root ./store").stdout == result.stdout
    back = pitstore(f"pitstore snapshot diff {new} {old} --root ./store").stdout.splitlines()
    assert back[:2] == [f"from {new}", f"to   {old}"]
    same = pitstore(f"pitstore snapshot diff {new} --root ./store")
    assert (same.exit_code, same.stdout.splitlines()[-1]) == (0, "no differences")


@pytest.mark.parametrize(
    ("ids", "words"), [("", "'old'"), ("0123456789", "no snapshot '0123456789'"), ("abc", "short")]
)
def test_wrong_diff(ids: str, words: str) -> None:
    result = pitstore(f"pitstore snapshot diff {ids} --root ./store")
    assert (result.exit_code, result.stdout) == (2, "")
    assert words in result.stderr
