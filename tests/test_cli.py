"""The command line: what it prints, how it exits and what it says when something is wrong."""

import re
import shlex
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
from typer.testing import CliRunner, Result

from pitstore.cli import app
from pitstore.storage import open_storage

INGEST = "pitstore ingest synthetic --seed 7 --entities 2 --years 2 --root ./store"


def pitstore(command: str) -> Result:
    """Run a command line in this process, in the current folder."""
    name, *arguments = shlex.split(command)
    assert name == "pitstore"
    result = CliRunner().invoke(app, arguments)
    assert result.exception is None or isinstance(result.exception, SystemExit), result.exception
    return result


@pytest.fixture(autouse=True)
def folder(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.chdir(tmp_path)
    return tmp_path


@pytest.fixture
def snapshot() -> str:
    """The id of a small snapshot in ./store."""
    assert pitstore(INGEST).exit_code == 0
    return pitstore("pitstore build --root ./store").stdout.strip()


def a_data_file(root: Path) -> Path:
    return min((root / "data" / "facts" / "price").rglob("*.parquet"))


# The commands of the first release, word for word. S1 stands for the printed id.
RELEASE = (
    "uv run pitstore ingest synthetic --seed 7 --entities 200 --years 15 --root ./store",
    "uv run pitstore build --root ./store",
    "uv run pitstore snapshot verify --root ./store --id S1",
)


def installed(command: str) -> "subprocess.CompletedProcess[str]":
    """Run a command line with the installed `pitstore`, as `uv run` would."""
    script = Path(sys.executable).with_name("pitstore")
    words = shlex.split(command.removeprefix("uv run "))
    assert words[0] == "pitstore"
    return subprocess.run([script, *words[1:]], capture_output=True, text=True, check=False)


def test_the_commands_of_the_first_release(folder: Path) -> None:
    ingest, build, verify = RELEASE
    done = installed(ingest)
    assert (done.returncode, done.stderr) == (0, "")
    done = installed(build)
    assert (done.returncode, done.stderr) == (0, "")
    assert re.fullmatch(r"[0-9a-f]{64}\n", done.stdout)
    verify = verify.replace("S1", done.stdout.strip())
    done = installed(verify)
    assert (done.returncode, done.stdout, done.stderr) == (0, "verified\n", "")

    shutil.copytree("store", "copy")
    damaged = a_data_file(folder / "copy")
    damaged.write_bytes(damaged.read_bytes()[:-1] + b"?")
    done = installed(verify.replace("./store", "./copy"))
    assert done.returncode == 1
    assert damaged.relative_to(folder / "copy").as_posix() in done.stdout
    assert "verified" not in done.stdout.splitlines()
    assert installed(verify).returncode == 0


def test_python_can_run_the_package() -> None:
    done = subprocess.run(
        [sys.executable, "-m", "pitstore", "--help"], capture_output=True, text=True, check=False
    )
    assert done.returncode == 0
    assert "Usage: pitstore " in done.stdout


def test_ingest_prints_the_id_and_keeps_the_settings() -> None:
    first = pitstore(INGEST)
    assert re.fullmatch(r"000001-synthetic-[0-9a-f]{8}\n", first.stdout)
    assert pitstore(INGEST).stdout == first.stdout  # the same rows again change nothing
    record = Path("store/ingests", f"{first.stdout.strip()}.json").read_text()
    assert '"settings":{"entities":"2","seed":"7","years":"2"}' in record


def test_build_twice_gives_one_snapshot(snapshot: str) -> None:
    assert pitstore("pitstore build --root ./store").stdout == f"{snapshot}\n"
    assert pitstore("pitstore snapshot list --root ./store").stdout == f"{snapshot}  newest\n"


def test_list_marks_the_newest(snapshot: str) -> None:
    for seed in (8, 9):
        pitstore(INGEST.replace("--seed 7", f"--seed {seed}"))
        newest = pitstore("pitstore build --root ./store").stdout.strip()
    lines = pitstore("pitstore snapshot list --root ./store").stdout.splitlines()
    assert len(lines) == 3
    assert [line for line in lines if " " in line] == [f"{newest}  newest"]
    assert snapshot in lines


def test_list_still_works_without_a_newest(snapshot: str) -> None:
    Path("store/LATEST").unlink()
    assert pitstore("pitstore snapshot list --root ./store").stdout == f"{snapshot}\n"


def test_list_of_an_empty_store() -> None:
    result = pitstore("pitstore snapshot list --root ./store")
    assert (result.exit_code, result.stdout) == (0, "")
    assert "no snapshots" in result.stderr


@pytest.mark.parametrize("chosen", ["", "--id {id}", "--id {id:.8}"])
def test_show_lists_every_file(snapshot: str, chosen: str) -> None:
    result = pitstore(f"pitstore snapshot show --root ./store {chosen.format(id=snapshot)}")
    first, *lines = result.stdout.splitlines()
    files = open_storage("store").manifest(snapshot).files
    assert first == f"{snapshot}: {len(files)} files, {sum(file.rows for file in files)} rows"
    assert [line.split() for line in lines] == [
        [file.sha256, str(file.rows), file.path] for file in files
    ]


def test_verify_takes_the_newest_by_default(snapshot: str) -> None:
    assert pitstore("pitstore snapshot verify --root ./store").stdout == "verified\n"


def test_verify_names_every_problem(snapshot: str) -> None:
    changed, gone, *_ = sorted(Path("store/data/facts/price").rglob("*.parquet"))
    changed.write_bytes(b"not Parquet")
    gone.unlink()
    result = pitstore(f"pitstore snapshot verify --root ./store --id {snapshot}")
    assert result.exit_code == 1
    assert len(result.stdout.splitlines()) == 2
    assert f"{gone.relative_to('store').as_posix()}: missing" in result.stdout


def test_build_refuses_a_damaged_store(snapshot: str) -> None:
    a_data_file(Path("store")).unlink()
    result = pitstore("pitstore build --root ./store")
    assert (result.exit_code, result.stdout) == (1, "")
    assert result.stderr.startswith("error: data/facts/price/")


def test_show_of_a_damaged_manifest(snapshot: str) -> None:
    Path("store/snapshots", f"{snapshot}.json").write_text("{}")
    result = pitstore("pitstore snapshot show --root ./store")
    assert (result.exit_code, result.stdout) == (1, "")
    assert "is damaged" in result.stderr


@pytest.mark.parametrize(
    ("command", "words"),
    [
        ("pitstore build --root ./nowhere", "no rows"),
        ("pitstore build", "--root"),
        ("pitstore build --root s3://bucket/store", "only local folders"),
        ("pitstore biuld --root ./nowhere", "biuld"),
        ("pitstore ingest synthetic --entities 0 --root ./nowhere", "entities must be from 1"),
        ("pitstore ingest synthetic --years 1 --root ./nowhere", "years must be from 2"),
        ("pitstore ingest synthetic --seed x --root ./nowhere", "--seed"),
        ("pitstore snapshot verify --root ./nowhere", "no snapshot has been built"),
        ("pitstore snapshot verify --root ./nowhere --id abc", "too short"),
        ("pitstore snapshot show --root ./nowhere --id 0123456789", "no snapshot '0123456789'"),
    ],
)
def test_wrong_usage(command: str, words: str) -> None:
    result = pitstore(command)
    assert (result.exit_code, result.stdout) == (2, "")
    assert words in result.stderr
    assert not Path("nowhere").exists()


def test_a_file_where_the_store_should_be() -> None:
    Path("store").write_text("not a folder")
    result = pitstore(INGEST)
    assert (result.exit_code, result.stdout) == (1, "")
    assert result.stderr.startswith("error: ")
    assert "store" in result.stderr


def test_output_can_be_cut_off(snapshot: str) -> None:
    script = Path(sys.executable).with_name("pitstore")
    done = subprocess.run(
        f"{shlex.quote(str(script))} snapshot show --root ./store | head -n 1",
        shell=True, capture_output=True, text=True, check=False,
    )  # fmt: skip
    assert done.stdout.startswith(snapshot)
    assert done.stderr == ""
