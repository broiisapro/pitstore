"""`pitstore serve`: the web API from the command line."""

import signal
import socket
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

import polars as pl
import pytest

from pitstore.service import PitClient, ServiceError
from pitstore.storage import open_storage
from pitstore.store import PitStore
from pitstore.synthetic import generate
from tests.test_cli import pitstore
from tests.test_cli_query import ASOF, FIELDS, built, folder
from tests.test_storage_s3 import CONFIG, a_place, needs_server

__all__ = ["built", "folder"]  # a store with 20 companies in the current folder

REPOSITORY = Path(__file__).parents[1]
QUESTION: dict[str, Any] = {"universe": "synth_all", "fields": FIELDS.split(","), "asof": ASOF}
SCRIPT = Path(sys.executable).with_name("pitstore")


@pytest.fixture
def port() -> int:
    with socket.socket() as free:
        free.bind(("127.0.0.1", 0))
        found: int = free.getsockname()[1]
    return found


def ask_and_stop(port: int, *options: str) -> pl.DataFrame:
    """Start a server, ask it one question and stop it with Ctrl-C."""
    command = [SCRIPT, "serve", "--port", str(port), *options]
    server = subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    try:
        with PitClient(f"http://127.0.0.1:{port}") as pit:
            deadline = time.monotonic() + 60
            while True:
                try:
                    answer = pit.features(**QUESTION)
                    break
                except ServiceError:
                    assert server.poll() is None, server.communicate()
                    assert time.monotonic() < deadline
                    time.sleep(0.05)
    finally:
        server.send_signal(signal.SIGINT)
        out, errors = server.communicate(timeout=60)
    assert (server.returncode, out) == (0, "")
    assert errors == f"serving on http://127.0.0.1:{port} until you press Ctrl-C\n"
    return answer


def test_answers_until_it_is_stopped(port: int) -> None:
    answer = ask_and_stop(port, "--root", "./store")
    assert answer.equals(PitStore("store").features(**QUESTION))


@needs_server
def test_answers_from_s3(port: int, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    in_folder = PitStore("store").features(**QUESTION)
    monkeypatch.chdir(REPOSITORY)  # where the settings file is
    # Only the settings may lead to the server.
    monkeypatch.delenv("AWS_ENDPOINT_URL", raising=False)
    monkeypatch.delenv("AWS_ENDPOINT_URL_S3", raising=False)
    with a_place("s3", tmp_path) as place:
        storage = open_storage(str(place), CONFIG)
        storage.append("synthetic", generate(7, 20, 3))
        storage.build()
        answer = ask_and_stop(port, "--root", str(place), "--config", str(CONFIG))
    assert answer.height > 10
    assert answer.equals(in_folder)


def test_a_taken_port(port: int) -> None:
    with socket.socket() as taken:
        taken.bind(("127.0.0.1", port))
        taken.listen()
        # In a process of its own, which can be stopped if it serves after all.
        command = [SCRIPT, "serve", "--root", "./store", "--port", str(port)]
        done = subprocess.run(command, capture_output=True, text=True, check=False, timeout=60)
    assert (done.returncode, done.stdout) == (1, "")
    assert done.stderr.startswith(f"error: can't listen on 127.0.0.1:{port}")
    assert len(done.stderr.splitlines()) == 1


def test_without_the_extra_packages() -> None:
    code = "import sys; sys.modules['fastapi'] = None; from pitstore.cli import app; app()"
    command = [sys.executable, "-c", code, "serve", "--root", "./store"]
    done = subprocess.run(command, capture_output=True, text=True, check=False, timeout=60)
    assert (done.returncode, done.stdout) == (1, "")
    assert done.stderr.startswith("error: the web API needs more packages")
    assert len(done.stderr.splitlines()) == 1


@pytest.mark.parametrize(
    ("options", "words"),
    [
        ("--root ./nowhere", "no snapshot has been built"),
        ("--root ./store --port 0", "--port"),
        ("--root ./store --port 65536", "--port"),
        ("", "--root"),
    ],
)
def test_wrong_usage(options: str, words: str) -> None:
    result = pitstore(f"pitstore serve {options}")
    assert (result.exit_code, result.stdout) == (2, "")
    assert words in result.stderr


def test_help_needs_no_extra_packages() -> None:
    code = (
        "import sys; sys.modules.update(dict.fromkeys(('fastapi', 'uvicorn', 'starlette')))\n"
        "from pitstore.cli import app; app()"
    )
    for arguments in (["serve", "--help"], ["build", "--help"]):
        done = subprocess.run(
            [sys.executable, "-c", code, *arguments], capture_output=True, text=True, check=False
        )
        assert (done.returncode, done.stderr) == (0, "")
