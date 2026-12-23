"""`--config`: every command on a store that isn't on this computer."""

from collections.abc import Iterator
from pathlib import Path

import pytest

from tests.test_cli import INGEST, pitstore
from tests.test_storage_s3 import CONFIG, Place, a_place, needs_server

QUERY = "--universe synth_all --fields close_adj,ret_21d --asof 2018-06-29T22:00:00Z"
COMMANDS = {
    "build": "pitstore build",
    "list": "pitstore snapshot list",
    "show": "pitstore snapshot show",
    "verify": "pitstore snapshot verify",
    "diff": "pitstore snapshot diff {id}",
    "qa": "pitstore qa",
    "query": f"pitstore query {QUERY}",
    "lineage": "pitstore lineage --query query.yaml",
}


@pytest.fixture
def folder(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.chdir(tmp_path)
    Path("query.yaml").write_text(
        "universe: synth_all\nfields: [ret_21d]\nasof: 2018-06-29T22:00:00Z\n"
    )
    return tmp_path


@pytest.fixture
def place(tmp_path: Path) -> Iterator[Place]:
    """Made before the folder changes, because the settings may be a relative path."""
    with a_place("s3", tmp_path) as found:
        yield found


@needs_server
def test_every_command_says_the_same_on_s3(place: Place, folder: Path) -> None:
    config = Path(__file__).parents[1] / (CONFIG or "")
    there = f"--root {place} --config {config}"
    here = "--root ./store"
    ingest = INGEST.removesuffix(here)
    assert pitstore(f"{ingest} {there}").stdout == pitstore(f"{ingest} {here}").stdout
    built = pitstore(f"pitstore build {here}").stdout.strip()
    for name, command in COMMANDS.items():
        command = command.format(id=built)
        on_s3, in_folder = pitstore(f"{command} {there}"), pitstore(f"{command} {here}")
        assert (name, on_s3.exit_code) == (name, 0), on_s3.stderr
        assert (name, on_s3.stdout) == (name, in_folder.stdout)
        assert on_s3.stdout


EVERY = {  # but `repro` and `serve`
    **COMMANDS,
    "ingest synthetic": "pitstore ingest synthetic",
    "ingest boc": "pitstore ingest boc",
    "ingest sec": "pitstore ingest sec",
    "ingest tiingo": "pitstore ingest tiingo",
}


@pytest.mark.parametrize("name", EVERY)
def test_settings_are_read_before_anything_else(name: str, folder: Path) -> None:
    Path("s3.yaml").write_text("endpoint: http://127.0.0.1:1\nbucket: mine\n")
    command = EVERY[name].format(id="0123456789")
    result = pitstore(f"{command} --root s3://bucket/store --config s3.yaml")
    assert (result.exit_code, result.stdout) == (2, "")
    assert "s3.yaml may only name an endpoint and a region" in result.stderr


@pytest.mark.parametrize(
    ("options", "words"),
    [
        ("--root ./store --config s3.yaml", "settings for S3 don't fit a local folder"),
        ("--root s3://bucket/store --config nowhere.yaml", "nowhere.yaml"),
        ("--root s3://bucket/store --config .", "--config"),
    ],
)
def test_wrong_settings(options: str, words: str, folder: Path) -> None:
    Path("s3.yaml").write_text("region: us-east-1\n")
    result = pitstore(f"pitstore build {options}")
    assert (result.exit_code, result.stdout) == (2, "")
    assert words in result.stderr
    assert not Path("store").exists()
