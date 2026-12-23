"""`pitstore serve`: the web API from the command line."""

import signal
import socket
import subprocess
import sys
import time
from pathlib import Path

import pytest

from pitstore.service import PitClient, ServiceError
from pitstore.store import PitStore
from tests.test_cli import pitstore
from tests.test_cli_query import ASOF, FIELDS, built, folder

__all__ = ["built", "folder"]  # a store with 20 companies in the current folder

SCRIPT = Path(sys.executable).with_name("pitstore")


@pytest.fixture
def port() -> int:
    with socket.socket() as free:
        free.bind(("127.0.0.1", 0))
        found: int = free.getsockname()[1]
    return found


def test_answers_until_it_is_stopped(port: int) -> None:
    command = [SCRIPT, "serve", "--root", "./store", "--port", str(port)]
    server = subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    fields = FIELDS.split(",")
    try:
        with PitClient(f"http://127.0.0.1:{port}") as pit:
            deadline = time.monotonic() + 60
            while True:
                try:
                    answer = pit.features(universe="synth_all", fields=fields, asof=ASOF)
                    break
                except ServiceError:
                    assert server.poll() is None, server.communicate()
                    assert time.monotonic() < deadline
                    time.sleep(0.05)
    finally:
        server.send_signal(signal.SIGINT)
        out, errors = server.communicate(timeout=60)
    assert answer.equals(PitStore("store").features(universe="synth_all", fields=fields, asof=ASOF))
    assert (server.returncode, out) == (0, "")
    assert errors == f"serving on http://127.0.0.1:{port} until you press Ctrl-C\n"


def test_a_taken_port(port: int) -> None:
    with socket.socket() as taken:
        taken.bind(("127.0.0.1", port))
        taken.listen()
        # In a process of its own, which can be stopped if it serves after all.
        command = [SCRIPT, "serve", "--root", "./store", "--port", str(port)]
        done = subprocess.run(command, capture_output=True, text=True, check=False, timeout=60)
    assert (done.returncode, done.stdout) == (1, "")
    assert f"error: can't listen on 127.0.0.1:{port}" in done.stderr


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
