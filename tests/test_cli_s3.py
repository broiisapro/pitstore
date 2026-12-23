"""`--config`: the settings of a store on S3.

`test_store.py` and `test_cli_serve.py` have more tests with a real server.
"""

from pathlib import Path

import pytest

from tests.test_cli import pitstore
from tests.test_storage_s3 import CONFIG, a_place, needs_server

ASOF = "2018-06-29T22:00:00Z"
QUERY = f"--universe synth_all --fields close_adj,ret_21d --asof {ASOF}"
EVERY = {
    "bench": "pitstore bench",
    "build": "pitstore build",
    "serve": "pitstore serve",
    "list": "pitstore snapshot list",
    "show": "pitstore snapshot show",
    "verify": "pitstore snapshot verify",
    "diff": "pitstore snapshot diff {id}",
    "qa": "pitstore qa",
    "query": f"pitstore query {QUERY}",
    "lineage": "pitstore lineage --query query.yaml",
    "materialize": f"pitstore materialize --fields ret_21d --asof {ASOF}",
    "repro": "pitstore repro --snapshot {id} --query query.yaml --out result",
    "ingest synthetic": "pitstore ingest synthetic",
    "ingest boc": "pitstore ingest boc",
    "ingest sec": "pitstore ingest sec",
    "ingest tiingo": "pitstore ingest tiingo",
}


@pytest.fixture
def folder(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.chdir(tmp_path)
    Path("query.yaml").write_text(
        "universe: synth_all\nfields: [ret_21d]\nasof: 2018-06-29T22:00:00Z\n"
    )
    return tmp_path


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


@needs_server
def test_bench_on_s3(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # Only the settings may lead to the server.
    monkeypatch.delenv("AWS_ENDPOINT_URL", raising=False)
    monkeypatch.delenv("AWS_ENDPOINT_URL_S3", raising=False)
    with a_place("s3", tmp_path) as place:
        store = f"--root {place} --config {CONFIG}"
        for command in ("ingest synthetic --entities 5 --years 2", "build", "bench"):
            result = pitstore(f"pitstore {command} {store}")
            assert result.exit_code == 0, result.stderr
    # One of the five has left by the end.
    assert "stored fields of 4 entities at one moment" in result.stdout
